# Sqwidix v0.0.2 — клиентский UX-контракт

**Статус:** целевая UX-спецификация полного клиента. Код в рамках этой работы не менялся. Документ не утверждает, что перечисленное уже работает: каждое место помечено `[есть]`, `[частично]`, `[новое]` или `[протокол]`.

**Дата среза:** 2026-11-30. Ссылки `path:line` — на фактический код `harness-app/src/renderer` на эту дату.

**Редакция 2 (2026-11-30, docs only):** унифицирован Stop (composer/sidebar/header — одно действие), разведены ранний graceful Stop и поздний interrupt, зафиксирован root-only `ask_user`, уточнены фокус/Enter, enum `read_only|ask|full`, 10 страниц Settings, close/crash, узкий экран/touch и EN/RU. Код не менялся; новые acceptance ID — §17K.

**Канонический протокол:** `../PROTOCOL.md` — единственный источник истины для envelope/status/answer/options. Где этот документ расходится с `PROTOCOL.md` (например, `stage.status passed` vs wire `done`, options как объекты vs строки), приоритет у `PROTOCOL.md`; расхождения перечислены в `PROTOCOL.md §12`. `ask_user`/`stage` входят в v0.0.2 (поздняя фаза для реального engine); это не v2.

**Термины статуса фазы:** «ранний срез» = фаза 0.5 fake-core и фаза 4 UI до поздней фазы; «поздняя фаза» = фаза 6 `SCOPE.md §1`. Для Stop это критично: ранний срез умеет только `graceful`; `interrupt` — поздняя фаза v0.0.2 (не v2), включается только при `ready.capabilities` с `interrupt`.

**Источники:**
`docs/sqwidix-v0.0.2/{README,DESIGN,FUNCTIONAL,PLAN,DECISIONS,ARCHITECTURE,SUBAGENTS,OTHER-HARNESSES,REVERSE-FINDINGS}.md`;
`harness-app/src/renderer/shell/{StudioShell,LeftSidebar,ConversationPane,Composer,RightTabbedPane}.tsx`;
`harness-app/src/renderer/settings/{SettingsView,AppearanceSection,ModelsPolicySection,UsageBudgetSection,NodesOpsSection}.tsx`;
`harness-app/src/renderer/components/{CommandPalette,PermissionCard,StudioDiffViewer,DiffViewer,WorkspaceApproval}.tsx`;
`harness-app/src/renderer/{i18n.tsx,studio.tsx,studio/types.ts,studio/conversations.ts,studio/preferences.ts}`;
`harness-app/src/renderer/styles/tokens.css`;
`harness-app/src/shared/bridge-contract.json`.

**Сокращения путей в ссылках:** `StudioShell.tsx`, `LeftSidebar.tsx`, `ConversationPane.tsx`, `Composer.tsx`, `RightTabbedPane.tsx` → `harness-app/src/renderer/shell/`; `SettingsView.tsx`, `AppearanceSection.tsx`, `ModelsPolicySection.tsx`, `UsageBudgetSection.tsx`, `NodesOpsSection.tsx` → `harness-app/src/renderer/settings/`; `CommandPalette.tsx`, `PermissionCard.tsx`, `StudioDiffViewer.tsx`, `DiffViewer.tsx`, `WorkspaceApproval.tsx` → `harness-app/src/renderer/components/`; `i18n.tsx`, `studio.tsx` → `harness-app/src/renderer/`; `studio/types.ts` → `harness-app/src/renderer/studio/types.ts`; `app.css`, `tokens.css` → `harness-app/src/renderer/styles/`; `actions.py`, `loop.py` → `harness/src/harness/`; `bridge-contract.json` → `harness-app/src/shared/`.

---

## 0. Решения, которые нельзя потерять

1. **Sqwidix — полный клиент**, а не только чат: окно, sidebar, задачи/проекты, чат, composer, инспектор, настройки, permissions, diff, usage.
2. **`ask_user` и `stage` входят в v0.0.2 и не откладываются.** Root docs (`README/DESIGN/PLAN/DECISIONS/ARCHITECTURE/SUBAGENTS`) синхронизированы с этим решением; ранее они относили их к v2. Клиент обязан показывать карточку вопроса и этапы; движок обязан отдавать `question`/`stage.*` в v0.0.2 (поздняя фаза), иначе UI будет мёртвым.
3. **Сначала fake-core, потом настоящий sidecar.** Первый срез — UI на fake-core; fake-core не пишет в проект и не выдаёт себя за реальный движок.
4. **Существующие компоненты переиспользуются**, а не переписываются: `StudioShell`, `LeftSidebar`, `ConversationPane`, `Composer`, `RightTabbedPane`, `SettingsView`, `CommandPalette`, `PermissionCard`, `StudioDiffViewer`, `i18n`, `tokens.css`.
5. **Никаких тихих действий:** без `Start` цикл не начинается; запись/сеть/опасные действия — по режиму; «не проверено» не выдаётся за успех.
6. **Права — не из промпта:** `read-only` / `ask` / `full` проверяет приложение; `never` из UI не выставляется; `full` не обходит жёсткий пол.
7. **Один активный цикл на проект**, разные папки — разные циклы; `Стоп` всегда доступен локально.
8. **EN/RU, клавиатура, фокус, узкий экран** — часть определения готовности, а не полировка после.
9. **Один Stop, одна семантика.** Composer, header, sidebar и будущий global Stop посылают одно и то же `cycle.stop`; текущие два поведения (`Composer.tsx:67` — мгновенный demo-stop; `requestStopThread` в `studio.tsx:112-115` — подтверждение через `PermissionCard`) не переносятся в цикл. Stop не открывает permission-карточку.
10. **Ранний Stop — только graceful.** В раннем срезе нет диалога «прервать сейчас» и нет обещания мгновенного прерывания (`FUNCTIONAL.md §4`). `Stopping…` и terminal `stopped partial:true` — норма.
11. **Interrupt и глобальный Stop — поздняя фаза v0.0.2.** Они не отправлены в v2, но и не выдаются за раннюю готовность. Interrupt доступен только при capability `interrupt`; global Stop — только при `stop_all`. Пока capability нет, UI скрывает/disabled с причиной, а не имитирует.
12. **`ask_user` root-only в v0.0.2.** Критики/клиенты/ревьюеры `can_ask_user:false`; вопросы субагентов и `Asked N` у субагентов — не ранняя и не поздняя гарантия v0.0.2, пока протокол явно не разрешит `source` ребёнка.

---

## 1. Границы, термины и расхождения

### 1.1. Как читать статусы

| Метка | Значение |
|---|---|
| `[есть]` | Подтверждено в текущем коде `harness-app/src/renderer`; поведение можно переиспользовать |
| `[частично]` | Компонент/паттерн есть, но не покрывает целевой сценарий |
| `[новое]` | Компонента/поведения нет; нужно проектировать и добавлять |
| `[протокол]` | Требует поля/события/команды в sidecar или bridge; в текущем контракте отсутствует |
| `[демо]` | Существующая локальная симуляция; не является реальным агентом/движком |

### 1.2. Обязательное изменение scope: `ask_user` и `stage` — в v0.0.2

**Решение владельца от 2026-11-30:** вопросы агента пользователю и этапы нужны в v0.0.2, не в v2. Настоящий документ фиксирует это для клиента и для клиентского контракта событий.

Что это меняет:

- В v0.0.2 входят: действие `ask_user`, событие `question`, состояние `waiting_user`, команда `answer`, очередь вопросов, карточка вопроса, `Asked N`, блокировка зависимой ветки.
- В v0.0.2 входят: объект `stage` как логическая группировка шагов, события `stage.started`/`stage.finished`, поле `stage_id` у шага, карточки «Этап N/M», итог этапа, группировка шагов в итоговом отчёте.
- UI **не имеет права** скрывать эти элементы за флагом «v2» и не имеет права выдумывать их, если движок их не прислал. Если событий нет — честный fallback: только `Шаг N` и плашка «Движок не передал этапы».
- Клиентский fake-core обязан эмулировать `question`/`stage.*` в v0.0.2, чтобы экраны и состояния были достижимы и тестируемы. Настоящий sidecar обязан реализовать их до приёмки v0.0.2, а не после.

**Факт кода (не выдавать за готовое):**

- `harness/src/harness/actions.py:25-41` — 13 действий, `ask_user` нет; `jev_ask` — вопрос к JEV-классификатору, не владельцу.
- `harness/src/harness/loop.py` — есть `step`, но нет объекта `stage`; `stage.started` не эмитится.
- `harness-app/src/shared/bridge-contract.json` — нет `cycle.*`; `task.run` — SSH/detach, не локальный путь.
- `harness-app/src/renderer/studio.tsx:126` — `permissionMode: t("Local","Локально")`; реальных wire-режимов `read_only/ask/full` нет, это локализованная заглушка.
- В renderer нет карточек вопроса/этапа; `RightTabbedPane` показывает локальный «План», а не stage-объекты.

**Статус функций v0.0.2 (явно, чтобы не было «v2» и не было ложной готовности):**

| Функция | Fake-core UI | Реальный engine | В v0.0.2? | Если событий/capability нет |
|---|---|---|---|---|
| `ask_user`, `question`, `waiting_user`, `answer` | фаза 0.5: карточка и очередь обязательны | поздняя фаза 6 (`SCOPE.md §1`) | **да**, не v2 | карточки нет; `Asked N` не рисуется; fallback — обычный чат |
| `stage`, `stage.started/finished`, `stage_id` | фаза 0.5: этапы эмулируются | поздняя фаза 6 | **да**, не v2 | только `Шаг N` + плашка «Движок не передал этапы»; N/M не выдумывается |
| `stop(interrupt)`, `aborted`, `effect`, `stop.deferred` | фаза 0.5: fake-сценарий для UI | поздняя фаза 6 | **да**, не v2 | ранний срез: только graceful Stop; «прервать сейчас» скрыт до capability `interrupt` |
| глобальный `Стоп`/`Стоп всех`, `↻ N` | фаза 0.5: fake global stop | поздняя фаза 6 | **да**, не v2 | ранний срез: локальный Stop текущего цикла; global badge/Stop скрыт до `stop_all` |
| per-child stop (`target:"child"`) | не гарантируется | `unsupported` до отдельной работы | решение владельца, не ранняя | кнопка `Stop` ребёнка disabled с причиной; не имитировать |

Правило: `ready.capabilities` (`ask_user|stage|interrupt|permission|follow`, `PROTOCOL.md §5`) и host-bridge capabilities (`stop_all` из `app.info`/`cycle.status`) — единственный переключатель видимости поздних элементов. Отсутствие capability не является ошибкой рендера, но и не маскируется под работающую функцию.

### 1.3. Документы, которые нужно привести в соответствие (выполнено)

Это не переписывание истории, а список расхождений, которые создаёт решение §1.2. На 2026-11-30 root docs обновлены; статусы тестов — `NOT RUN`.

| Документ | Что изменено |
|---|---|
| `README.md` | Scope: `ask_user`/`question`/`waiting_user` и `stage`/`stage.started` — v0.0.2, поздняя фаза; «Current engine gaps» остаётся фактом до реализации |
| `DESIGN.md` | §1, §2, §4, §5, §7, §8: `[v2]` убран; карточка вопроса и «этап N/M» — поздняя фаза; fake-core эмулирует |
| `FUNCTIONAL.md` | §1, §3.1, §8, §15, §16: `ask_user` и `stage` — работы v0.0.2 (поздняя фаза), не «позже»/v2; инвариант №6 — `NOT RUN` |
| `PLAN.md` | Work items `ask_user`/`stage` — фазы 0.5 UI fake / 6 late; `stage-question-present` на fake-core + fallback; traceability `NOT RUN` |
| `DECISIONS.md` | §3 (таблица границ), §4 (ответ критику), §6 (открытые вопросы): v0.0.2, поздняя фаза; не v2 |
| `ARCHITECTURE.md` | §3 (события `question`, `stage.started/finished`, `answer`), §4 (`waiting_user`), §9 (UI-контракт), §10 (тесты), §11 (порядок) |
| `SUBAGENTS.md` | §2/§5/§8/§9: `can_ask_user`/`Asked N` — v0.0.2, поздняя фаза; критики по-прежнему `false`; registry all call sites |
| `OTHER-HARNESSES.md` | §10/§11/§12: v2-утверждение убрано; поздняя фаза v0.0.2; security/engine gaps добавлены |
| `REVERSE-FINDINGS.md` | §7/§9: ограничения реализации, лицензии/quarantine; вопросы hooks/skills не блокируют `ask_user`/`stage` |

**Канон сообщений:** `../PROTOCOL.md`; статусы/имена тестов — `../PLAN.md §Test manifest`.

### 1.4. Термины и соответствие коду

| Термин UI | Значение | В коде сейчас |
|---|---|---|
| **Workspace** | Окно/приложение целиком | `StudioShell` |
| **Project** | Открытая папка проекта | `FolderDto`, `folderId`, `LeftSidebar` секция «Проекты» |
| **Task** | Одна задача/диалог в проекте; в коде — thread | `StudioThread`, `threads`, `New thread` |
| **Cycle** | Одна ограниченная цель в задаче/проекте | Объекта нет; `AgentLoop` + сессия |
| **Stage** | Логическая группа шагов с проверяемой целью | Объекта нет; есть `step` |
| **Step** | Один ответ модели и одно действие/наблюдение | `loop.py`, `step` |
| **Subagent** | Отдельная сессия со своим prompt/инструментами/моделью | Локального реестра нет; `children.py` знает `lead/coder/researcher/browser` |
| **Role** | Сохранённый шаблон субагента, не режим чата | `roles/local/*.md` ещё нет |
| **Skill** | Рецепт/инструкция в контексте; не субагент и не права | `skills.py`/SkillBook, не подключён к `AgentLoop` |
| **Command** | Слэш-команда/быстрое действие | Есть палитра действий; страницы Commands нет |
| **Hook** | Точка расширения до/после события | `hooks.py` — 4 события; UI нет |
| **MCP** | Внешний сервер инструментов | UI/моста нет |
| **Question** | Вопрос агента владельцу (`ask_user`) | Действия/события нет; `jev_ask` — не это |
| **Permission** | Разрешение на конкретное действие | Bool `confirm` + `PermissionCard`; scope-кнопок нет |

Важно различать:

- **`question` (`ask_user`)** — вопрос по существу работы, с вариантами и свободным ответом; ответ влияет на зависимую ветку.
- **`permission` (`confirm`)** — разрешение на действие (запись, сеть, выход за папку); это не вопрос о выборе курса.
- **`jev_ask`** — внутренний вопрос к JEV-классификатору; в UI владельца не показывается.
- **`stage`** — группировка шагов; **не** checkpoint и **не** отдельный объект прав. Checkpoint остаётся у `Session.write_checkpoint`.

### 1.5. Что не входит в v0.0.2 (non-goals)

Серверный режим, третий арбитр, субагенты-искатели идей, board/narrator, `stop(interrupt)`, per-write checkpoint, глобальный межпапочный `Стоп` — **не non-goals, а v0.0.2, поздняя фаза** (решение владельца сохранено, в v2 не отправляется). В non-goals остаются marketplace/plugins, произвольный shell, computer use, замена серверного роя/удалённой панели. `ask_user` и `stage` обязательны в v0.0.2 (поздняя фаза для реального engine).

---

## 2. Информационная архитектура

### 2.1. Иерархия

```
Workspace
└─ Project (папка)
   └─ Task (задача/диалог)
      └─ Cycle (цель; один активный на проект)
         └─ Stage 1..M (этап)
            ├─ Step 1..N (шаг)
            └─ Subagent 1..K (роль, отдельный контекст)
```

Правая панель — инспектор выбранной сущности (diff, этапы, субагенты, usage, диагностика). Настройки — модальный экран поверх всего.

### 2.2. Широкий экран (≥ 900 px)

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ ┌──────────┐ ┌──────────────────────────────────────┐ ┌───────────────────┐ │
│ │ SIDEBAR  │ │ CHAT                                  │ │ INSPECTOR         │ │
│ │          │ │                                       │ │                   │ │
│ │ Sqwidix  │ │ Fix draft loss          harness-app    │ │ [Diff][Stages]    │ │
│ │ + New    │ │ Engine: fake-core · Stage 2/4 · 01:12 │ │ [Subagents][Usage]│ │
│ │ Search   │ │ ───────────────────────────────────── │ │ [Nodes]           │ │
│ │          │ │ You: ...                              │ │                   │ │
│ │ Pinned   │ │ [Stage 2/4 · Drafts survive nav]      │ │ Files 3           │ │
│ │  * task  │ │ [Subagent critic-general Active]      │ │ src/a.ts Modified │ │
│ │          │ │ [Question · waiting for you]          │ │ src/b.ts Conflict │ │
│ │ Tasks    │ │ [Permission · write]                  │ │                   │ │
│ │  Active  │ │ ...                                   │ │                   │ │
│ │  Done    │ │ [Stage 3/4 · passed]                  │ │ [Rollback]        │ │
│ │          │ │ [Summary · cycle finished]            │ │ (live cycle only) │ │
│ │ Projects │ │                                       │ │                   │ │
│ │  folder  │ │ ┌───────────────────────────────────┐ │ │                   │ │
│ │          │ │ │ Message…                          │ │ │                   │ │
│ │ Usage    │ │ │ [+] [read-only|ask|full] [model] ↑│ │ │                   │ │
│ │ Settings │ │ └───────────────────────────────────┘ │ │                   │ │
│ └──────────┘ └──────────────────────────────────────┘ └───────────────────┘ │
└──────────────────────────────────────────────────────────────────────────────┘
```

- `[частично]` `StudioShell` уже даёт три области, ресайз-разделители, rail при скрытой навигации и overlay-режимы (`StudioShell.tsx:12,20-46,77-157`).
- Ширина по умолчанию: sidebar 264 px, inspector 380 px (`StudioShell.tsx:80`); минимальная inspector — 320 px, максимум — 55% окна (`:87-92`).
- `[новое]` глобальный индикатор цикла `↻ 1` в rail/sidebar; сейчас его нет; цель — поздняя фаза (capability `stop_all`), не ранний срез.

### 2.3. Узкий экран (< 900 px)

```
┌──────────────────────────────────────┐
│ [=] Sqwidix        Fix drafts  [Stop]│
│ Stage 2/4 · 01:12      [Diff] [1.2k] │
├──────────────────────────────────────┤
│                                      │
│  You: ...                            │
│  ┌ Stage 2/4 · Drafts survive nav ─┐ │
│  │ Active · step 7 · [Hide]         │ │
│  └──────────────────────────────────┘ │
│  [critic-general · Active · Stop]    │
│  ┌ Question · waiting for you ─────┐ │
│  │ ( ) option 1  ( ) option 2       │ │
│  │ [free answer…]          [Answer] │ │
│  └──────────────────────────────────┘ │
│  [Permission · write]                │
│  ...                                 │
├──────────────────────────────────────┤
│ [Message…]                           │
│ [+][ask][model v]              [↑]   │
└──────────────────────────────────────┘
```

- `[есть]` < 900 px: rail сверху, навигация — drawer-overlay, инспектор — overlay, фон `inert`; фокус возвращается на opener (`StudioShell.tsx:48-75,82-106`).
- `[новое]` карточки этапа/вопроса/разрешения складываются в две строки; кнопки не уезжают за экран.

### 2.4. Слои и модальность

| Слой | Что | Поведение |
|---|---|---|
| 0 | Workspace (sidebar + chat + inspector) | Основной |
| 1 | Карточки в ленте (stage, question, permission, subagent) | Не модальные; чат остаётся доступным |
| 2 | Sidebar drawer / inspector overlay | `role=dialog`, `aria-modal`, focus trap, `Esc` закрывает |
| 3 | Command Palette | Модальный `<dialog>`; `Esc`; возврат фокуса |
| 4 | Settings | Модальный `<dialog>`; `Esc`; возврат фокуса |
| 4a | Stop choice (только поздняя фаза, capability `interrupt`) | Модальный диалог «Дождаться безопасного шага / Прервать сейчас»; default — graceful; `Esc` закрывает **без** остановки; после выбора `Stopping…` |
| 5 | Notice / toast | `role=status`, не перекрывает ввод; закрывается |

Карточка вопроса **никогда** не модальное окно: пользователь может читать историю и остановить цикл, не отвечая. Карточка разрешения — тоже в ленте; критическое разрешение блокирует только зависимую ветку.

### 2.5. Карта экранов

| ID | Экран | Статус | Основа/примечание |
|---|---|---|---|
| S-01 | Workspace, широкий | `[частично]` | `StudioShell`; нет цикла/этапов |
| S-02 | Workspace, узкий | `[частично]` | overlay-режимы есть |
| S-03 | Sidebar: задачи/проекты/pinned/search | `[частично]` | `LeftSidebar`; только threads/folders |
| S-04 | Поиск по задачам/проектам/сообщениям | `[частично]` | сейчас фильтр только по title в текущей папке |
| S-05 | Пустой workspace / новая задача | `[демо]` | Greeting/QuickActions — демо-подсказки |
| S-06 | Чат, обычный | `[частично]` | локальная симуляция |
| S-07 | Карточка запуска цикла | `[новое]` | `DESIGN.md §3`; нет компонента |
| S-08 | Статус активного цикла | `[новое]` | строка/плашка в треде |
| S-09 | Активный этап (Stage N/M) | `[новое]` | `[протокол]` stage.* |
| S-10 | Итог этапа | `[новое]` | stage.finished |
| S-11 | Карточка вопроса `ask_user` | `[новое]` | `[протокол]` question/answer |
| S-12 | Карточка разрешения | `[частично]` | `PermissionCard`; нет scope-кнопок |
| S-13 | Строка активного субагента | `[частично]` | локальный «рой» — макет, не реальные сессии |
| S-14 | Результат субагента | `[новое]` | findings/verdict |
| S-15 | Итог цикла | `[новое]` | summary-карточка |
| S-16 | Diff & Sync | `[частично]` | `StudioDiffViewer`; preview/staging, не цикл |
| S-17 | Инспектор: Diff/Stages/Subagents/Usage/Nodes | `[частично]` | сейчас Diff/Swarm/Plan/Nodes/agent |
| S-18 | Command Palette | `[есть]` | `CommandPalette`; нет Cycle/Stop |
| S-19 | Settings shell | `[есть]` | `SettingsView`; другая IA |
| S-20 | Settings → General | `[новое]` | сюда переносятся Workspaces/Resources/Diagnostics |
| S-21 | Settings → Appearance | `[есть]` | язык, темы, шрифты |
| S-22 | Settings → Model | `[частично]` | выбор локальной модели + режим |
| S-23 | Settings → Subagents | `[новое]` | полный редактор ролей |
| S-24 | Settings → Skills | `[новое]` | список/включение/детали |
| S-25 | Settings → Commands | `[новое]` | слэш-команды |
| S-26 | Settings → Hooks | `[новое]` | 10–12 событий, trust |
| S-27 | Settings → MCP | `[новое]` | серверы/инструменты/статус |
| S-28 | Settings → Usage | `[частично]` | счётчики сообщений; нет токенов/стоимости |
| S-29 | Settings → Data | `[новое]` | сессии, снимки, экспорт, удаление |
| S-30 | Восстановление после закрытия/краша | `[новое]` | `Продолжить с шага N`, diff |
| S-31 | Ошибки/медленные состояния | `[частично]` | notice есть; специфичных карточек нет |
| S-32 | Settings, узкий экран | `[частично]` | horizontal rail < 540 px |
| S-33 | Уведомления | `[частично]` | `st-notice`; нет очереди вопросов |

---

## 3. Workspace и sidebar

### 3.1. Схема sidebar

```
┌ Sqwidix ─────────────────────────────┐
│ [<] [>]              [поиск] [скрыть]│
│ + New task                  Ctrl+N   │
│ ⌕ Search tasks, projects…   Ctrl+K   │
├ Pinned ──────────────────────────────┤
│ * Fix draft loss            ↻ 2/4    │
│ * Review permissions        ? 1      │
├ Tasks ───────────────────────────────┤
│ Active (2)                           │
│  ↻ Drafts survive nav   Stage 2/4 12m│
│  ? Review permissions   Waiting   3m │
│ Waiting (1)                          │
│  ! provider error       Error     5m │
│ Completed (5)                        │
│  ✓ ...                               │
├ Projects ────────────────────────────┤
│ ▾ harness-app           +            │
│   Sqwidix docs          · 2 active   │
│ ▸ panel                 · 0 active   │
├ Recent ──────────────────────────────┤
│ ...                                  │
├ Footer ──────────────────────────────┤
│ Fake core · usage 12.4k · Settings  │
└──────────────────────────────────────┘
```

### 3.2. Что уже есть

- Wordmark «Harness», back/forward, кнопка скрытия (`LeftSidebar.tsx:64-69`).
- Действия: New thread, Nodes and diagnostics, Command Palette (`:71-75`).
- Проекты: список папок, добавить/отвязать (`:77-85`).
- Треды: поиск, Pinned/Recent, pin/unpin, Stop для running (`:57,87-96`).
- Footer: desktop/local mode, профиль, Settings (`:98-102`).
- Ctrl+N/Ctrl+B/Ctrl+K (`StudioShell.tsx:107-126`).

### 3.3. Целевое поведение

**Секции sidebar:**

1. **Header:** wordmark `Sqwidix` (внешнее имя; внутренние пакеты пока `harness`), back/forward, hide nav.
2. **Primary actions:** `New task` (Ctrl+N), `Search` (Ctrl+K / inline), `Command Palette`.
3. **Pinned:** закреплённые задачи и проекты. Пин задачи — существующий `pinned`; пин проекта — `[новое]`. Пустое состояние: «Закрепите задачу или проект».
4. **Tasks:** группы `Active`, `Waiting`, `Completed`, `Stopped/Failed`; сортировка по `updated`; внутри — статус, этап, время, badges. `Recent` — не отдельная сущность, а порядок внутри групп; если нужен отдельный блок, он не дублирует Completed.
5. **Projects:** папки; активные циклы/задачи; контекстное меню (открыть, настройки, отвязать). «Отвязать» не удаляет файлы; подтверждение.
6. **Footer:** статус движка (`Fake core`, `Local engine`, `Offline`, `Error`), usage-чип, Settings.

**Статусы задачи:**

| Статус | Badge | Действия | Источник |
|---|---|---|---|
| Draft/Idle | нет | Открыть, переименовать | `[новое]` |
| Active | `↻` + `Stage N/M` | Открыть, Stop | cycle events |
| Waiting question | `?` + `Asked N` | Открыть вопрос | `waiting_user` |
| Waiting permission | `!`/щит | Открыть карточку | permission |
| Blocked / Error | `!` | Открыть, Stop / Retry | error / model_error |
| Completed | `✓` | Открыть итог | finished |
| Failed/Stopped | `×`/`■` | Открыть итог, детали | error/stopped |

- Счётчик `Active N` в заголовке задачи/сайдбара — только по фактическим событиям, не по анимации.
- «Stop» в sidebar для running задачи — `[есть]` (`LeftSidebar.tsx:38,93`), но сейчас это остановка демо-таймера **через `ask`/`PermissionCard`** («Stop the local example?», `studio.tsx:112-115`); composer в это же время останавливает сразу (`Composer.tsx:67`). В целевой модели это один и тот же graceful Stop без permission-карточки: sidebar-кнопка посылает тот же `cycle.stop`, а подтверждение допускается только для «Стоп всех» (поздняя фаза) и hard kill.
- Статус задачи не рисуется из анимации: `Active` только при живом `cycle`/`child` событии; после закрытия/краха — `Stopped`/`Failed`/`Crashed` с причиной, не «Paused».

**Проекты:**

- Один проект = одна открытая папка. Один активный цикл на проект; задачи могут быть несколько.
- Переключение проекта не останавливает цикл; локальный Stop остаётся доступным. Глобальный статус `↻ 1` — поздняя фаза (capability `stop_all`); в раннем срезе его нет и он не имитируется.
- Пустой проект: «Откройте папку», выбор папки; без папки composer работает в «No folder» (`[есть]`).
- Проект можно закрепить `[новое]`; pinned projects показываются выше tasks.

**Pinned:**

- Задача: toggle pin, порядок — последние закреплённые сверху; сохраняется между запусками `[новое: persistence]`.
- Проект: toggle pin `[новое]`.
- Pinned не отменяет статус задачи; running pinned задача всё равно показывает Stop.

**Поиск:**

- `[есть]`: inline search в sidebar фильтрует `thread.title` в текущей папке (если папка выбрана) и показывает «No threads found» (`LeftSidebar.tsx:55,89,95`).
- `[новое]`: целевой поиск ищет по названию задачи, имени проекта и тексту сообщений; результат — строка с проектом и сниппетом; клик открывает задачу и подсвечивает совпадение. Индекс локальный, без сети.
- Поиск не должен отправлять содержимое в модель.
- Состояния: loading (index), empty query, no results, error; `Esc` очищает/закрывает; фокус возвращается на кнопку поиска.
- Глобальная палитра (`Ctrl+K`, `0.5 fake | 1..5 core (4–5) | 6 late`): единая `CommandPalette` (без дублирующего legacy `Quick Pick`) ищет действия + проекты + задачи с EN/RU-алиасами (`цикл/loop/stop/diff/rewind/export/settings`): «Вруби цикл…» (открывает `CycleLauncherCard`, `disabled` при `cycle_active`, без авто-старта; legacy `quality` в режиме цикла отключается), «Стоп» (`cycle.stop` graceful без `PermissionCard`; в `6 late` при `interrupt` → `StopChoiceDialog`), «Глобальный стоп» (`6 late`, только при capability `stop_all`, через `ConfirmDialog`), «Открыть Diff» (`Inspector → Diff` / overlay `< 900 px`), «Rewind» (`Diff Timeline` с `aria-current="step"`; просмотр Diff при активном цикле не блокируется, блокируется только `Rollback`), «Экспорт отчёта» (до закрытия `D4` — только redacted Markdown transcript, без секретов) и 10 deep-link команд `Settings → <section>` (`settings.general` .. `settings.data`, вынесенных в поиск/нижнюю группу, чтобы на `< 360 px` не вытеснять Проекты и Задачи). Ошибки RPC отображаются прямо в палитре (не закрывать её до `entry.run()`); IME-ввод не подтверждает команду по `Enter`; `Esc` закрывает палитру с возвратом фокуса на opener (включая все `settings.*` в узком drawer, условие `!entry.id.startsWith("settings")`) и никогда не останавливает цикл. `[новое]`

### 3.4. Состояния и доступность sidebar

- Пусто: нет проектов — CTA «Выбрать папку»; нет задач — «Новая задача» + подсказка.
- Загрузка: skeleton строк, не пустой экран.
- Ошибка: «Не удалось загрузить проекты» + Retry; не терять уже введённый draft.
- Длинные имена: `title` + `aria-label`, ellipsis; не ломать ряд.
- Running: Stop доступен по hover/focus, не только мышью.
- `aria-current="page"` для выбранной задачи `[есть]`; `aria-pressed` для проекта `[есть]`.
- Фокус: Tab по действиям → pinned → tasks → projects → footer; drawer закрывается `Esc`, фокус на opener.

---

## 4. Чат и лента

### 4.1. Header

```
┌ Chat ──────────────────────────────────────────────────────────────┐
│ Fix draft loss          harness-app     [Fake core] [read-only]     │
│ Cycle: Stage 2/4 · step 7 · 00:12:10        [Usage 12.4k] [Stop]   │
└────────────────────────────────────────────────────────────────────┘
```

- `[есть]` заголовок задачи, папка, offline-бейдж, Diff, toggle inspector (`ConversationPane.tsx:154-159`).
- `[новое]` статус движка честный: `Fake core` / `Local engine` / `Offline` / `Error`; бейдж `Fake core` / `Демо-ядро` отображается **всегда**, когда реальный движок не подключён (а не только в dev). Не писать `Offline`, если движок подключён.
- `[новое]` `read-only|ask|full` в header (дублирует composer, но всегда виден; во время активного цикла заблокирован от смены на лету, §5.5).
- `[новое]` `Cycle: Stage N/M · step K · timer` + Stop; на узком — две строки. При «до стопа» карточка запуска/детали показывают жёсткий денежный/токенный предохранитель (`budget fuse`).
- `[новое]` usage-чип (`0.5 fake | 1..5 core` фазы 3–5): токены/стоимость и cache hit rate (`n/a` при отсутствии кэш-метрик), если есть; иначе `Usage: n/a`. В `0.5 fake` значения помечаются префиксом `Fake ·` / `Демо-ядро (не реальный расход)`.

### 4.2. Типы сообщений

| Тип | Вид | Статус |
|---|---|---|
| user | текст пользователя | `[есть]` |
| assistant | markdown, спикер | `[есть]` (демо) |
| thought | раскрываемый шаг, не «reasoning» | `[есть]` |
| tool/activity | имя действия, длительность | `[есть]` |
| card | интерактивная карточка с actions | `[есть]` `LocalReplyCard` |
| stage | заголовок/итог этапа | `[новое]` |
| question | вопрос `ask_user` | `[новое]` |
| permission | разрешение | `[частично]` |
| subagent | строка/результат субагента | `[частично]` |
| summary | итог этапа/цикла | `[новое]` |
| error | ошибка с retry/stop | `[новое]` |
| system | восстановление, смена режима, отмена | `[новое]` |

Правило: сырые логи, JSON-события и chain-of-thought не показываются в основном чате; только результат и раскрываемые детали (`DESIGN.md §9`). По модели `Turn Process Folding` (`0.5 fake | 1..5 core` фазы 2.5–4) последовательные завершённые read-only вызовы (`read`, `search_files`/`grep`, `list_dir`) внутри этапа/хода сворачиваются инкрементально (по паттерну `Group Definitions` / `GroupTree` на уровне ссылок, без `O(N)` пересчёта всей ленты) в компактную строку («Прочитано N файлов · 1.4s ▸») с детерминированным ключом `(agent, stage_id ?? "main", first_seq)` и длительностью по `ts` (`started`→`completed`). Мутирующие `write`, `error`, `permission` и `question` разрывают группу и остаются видимыми; состояние раскрытия сохраняется при `replay + live` слиянии (`cycle.follow`) и подгрузке старых страниц.

### 4.3. Stage: модель, события, карточки

**Stage — это логическая группировка шагов с одной проверяемой целью, а не checkpoint и не отдельный объект прав.** Владелец checkpoint остаётся `Session.write_checkpoint`; stage не создаёт второй `checkpoint.json`.

**Минимальный клиентский контракт `[протокол]`** (канон — `../PROTOCOL.md §8`; при расхождении приоритет у него):

| Поле | Тип | Обязательно | Смысл |
|---|---|---|---|
| `id` | string | да | Уникален в цикле |
| `index` | int, 1-based | да | Номер этапа |
| `total` | int ≥ 1 или `null` | да | Всего этапов; `null` = явно неизвестно, UI не рисует `/M` |
| `title` | string | да | Короткое название |
| `goal` | string | да | Проверяемая цель этапа |
| `roles` | string[] | нет | Планируемые/запущенные роли |
| `status` | `pending\|running\|done\|failed\|partial\|aborted\|skipped` | да | Wire-статус; `running` — только активный/started; `stage.finished.status` — `done\|failed\|partial\|aborted\|skipped`; UI label `passed` для `done` |
| `summary` | string | да (в finished) | Что сделано |
| `evidence` | string[] | нет | Тесты/команды/факты |
| `not_checked` | string[] | нет | Что не проверено |
| `files` | string[] | нет | Изменённые файлы |
| `started_at`/`finished_at` | ISO string | да | Время |
| `partial` | bool | нет | Частичный результат |

События (пример сокращён; полный конверт `v/event_id/seq/cycle/session/ts/agent/stage_id` — `../PROTOCOL.md §2, §8`):

```json
{"v":1,"event":"stage.started","event_id":"ev-8","seq":8,"cycle":"c1","stage":{"id":"s2","index":2,"total":4,"title":"Drafts survive navigation","goal":"...","roles":["critic-general"],"status":"running"}}
{"v":1,"event":"step","event_id":"ev-9","seq":9,"cycle":"c1","step":7,"stage_id":"s2","agent":"root"}
{"v":1,"event":"stage.finished","event_id":"ev-12","seq":12,"cycle":"c1","stage":{"id":"s2","index":2,"total":4,"status":"done"},"status":"done","summary":"...","evidence":["pytest ..."],"not_checked":["..."],"files":["src/a.ts"]}
```

- `stage.updated` в v0.0.2 не требуется; UI обновляет активный этап по `step` и `child.*`.
- Если `total` неизвестно (`null`), показывать `Этап 2` без `/M`, а не выдумывать число. `total` — int ≥1 или `null` (`PROTOCOL.md §8`); UI не вводит свой потолок и не считает `null` ошибкой.
- **Пустой план:** sidecar обязан прислать implicit stage `{id:"main",index:1,total:1,title:"Цикл"}`; UI показывает `Этап 1/1`, а не «нет этапов» и не придуманное N/M.
- Если `stage.started` не пришёл (ранний режим фаз 3–5 без capability `stage` либо legacy sidecar), UI показывает `Шаг N` и нейтральную плашку «Этапы не переданы (ранний режим / без capability stage)»; **не** группирует шаги в вымышленные этапы и не рисует `1/1` без события. Не называть ранний sidecar фаз 3–5 «сломанным».
- Границы этапов определяет движок/агент, не UI. UI не «нарезает» шаги по таймеру.
- Wire-статус `done` отображается как UI-label `passed`; `failed|partial|aborted|skipped` — как есть, не «passed». В жизненном цикле ниже `passed` — только UI-label.

**Активный этап — карточка в ленте + строка статуса:**

```
┌ Stage 2/4 · Drafts survive navigation ─────────────────────────────┐
│ Goal: drafts must survive route changes                            │
│ Active · step 7 · 00:12:10 · roles: critic-general, qa-engineer     │
│ [Hide] [Show diff] [What is it doing?]                      [Stop] │
└────────────────────────────────────────────────────────────────────┘
```

- Заголовок `Stage N/M · <title>`; при старте — `aria-live="polite"` (не assertive).
- Свёрнутая карточка: одна строка `Stage 2/4 · step 7 · 00:12` + `Stop`.
- «What is it doing?» раскрывает текущие действия/субагентов, не сырые логи.
- `Stop` — graceful; после нажатия `Stopping…`, не «interrupt now». Это ранний срез; поздняя фаза с capability `interrupt` — только по §5.6 и §17K C-UX-111.
- Карточка не модальная; при прокрутке истории не «прыгает».

**Итог этапа:**

```
┌ Stage 2/4 · passed · 00:18:42 ─────────────────────────────────────┐
│ Done: 2 files, 12 tests, 1 reviewer verdict                        │
│ Not checked: mobile layout, Safari                                 │
│ Files: src/a.ts, src/b.ts                     [Show diff] [Open]   │
│ Review: pass · critic-general (2 findings), qa-engineer (0)        │
└────────────────────────────────────────────────────────────────────┘
```

- `passed` (wire `done`) — только если агент/ревьюер действительно вернул pass; иначе `failed`/`skipped`/`partial`/`aborted`.
- `not_checked` виден всегда, даже если пуст: «Not checked: none reported» (не выдавать за проверенное).
- Кнопки `Принять`/`Вернуть на доработку` — только если протокол этапа объявляет `review_required` и команда поддерживается; иначе скрыты. `[протокол]`
- Спор двух ролей: карточка с двумя аргументами; арбитр — **v0.0.2, поздняя фаза**; до него пауза/отчёт.

**Итог цикла:**

```
┌ Cycle finished · 2h 14m · 4 stages · 12 steps ─────────────────────┐
│ Result: 3 fixes, 12 tests, 2 reviewer reports                      │
│ Not checked: Safari, real device                                   │
│ Files: 4 changed · diff available        [Open Markdown] [Copy]    │
│ Stop reason: completed | user | deadline | error                    │
└────────────────────────────────────────────────────────────────────┘
```

Итог доступен после любого завершения (completed/stopped/error/recovered); «не проверено» и `partial` помечаются явно. Кнопка «Продолжить» — только если есть checkpoint и протокол resume; иначе не показывать.

**Stage lifecycle:**

```
pending ──stage.started──> active ──stage.finished(done)──────> passed (UI label)
                               ├──stage.finished(failed)────> failed
                               ├──stage.finished(partial)───> partial
                               ├──stage.finished(aborted)───> aborted
                               ├──stage.finished(skipped)───> skipped
                               └── cycle error/stop ────────> stopped/partial
```

При stop/close/error текущий stage закрывается `partial`/`aborted`, а не `done`, если агент не успел `stage_finish`; оставшиеся — `skipped`. `stage` не является checkpoint и не переживает close отдельно от checkpoint v3.

### 4.4. `ask_user`: карточка вопроса

**Контракт `[протокол]`** (канон — `../PROTOCOL.md §7`; при расхождении приоритет у него):

| Поле | Тип | Обязательно | Смысл |
|---|---|---|---|
| `question_id` | string | да | Уникален в цикле; повтор идемпотентен |
| `text` | string | да | Вопрос (1..2000) |
| `options` | `{id,label,description?}[]` | нет | Либо нет/пусто (только текст), либо 2–4 варианта; `id` уникален |
| `default` | option id | нет | Предвыбранный вариант; **не** отправляется сам; вне `options` — protocol error |
| `why` | string | нет | Зачем вопрос / что блокирует |
| `step` | int | да | Шаг, на котором задан |
| `stage_id` | string | да, если есть stage | Этап |
| `branch` | string | да | Зависимая ветка |
| `source` | string | да | `root`; `child` — не в v0.0.2 (root-only) |

События/команды (сокращённо; полный конверт — `../PROTOCOL.md §2`):

```json
{"v":1,"event":"question","event_id":"ev-14","seq":14,"cycle":"c1","session":"s-1","question_id":"q1","text":"Which draft store should I use?","options":[{"id":"local","label":"localStorage"},{"id":"idb","label":"IndexedDB"}],"default":"local","why":"The choice affects migration","step":7,"stage_id":"s2","branch":"main","source":"root"}
{"v":1,"id":"a1","cmd":"answer","question_id":"q1","option_id":"local"}
{"v":1,"id":"a2","cmd":"answer","question_id":"q1","text":"Use the existing store"}
```

- `question` — не `permission`; вопрос не даёт прав и не обходит опасные действия.
- **Root-only в v0.0.2:** вопрос задаёт основной агент; `source` ребёнка не появляется, `can_ask_user:false` у критиков/клиентов/ревьюеров. UI не показывает `Ask`/`Asked N` у субагента, пока протокол не разрешит child-вопросы отдельной работой.
- `waiting_user` — только для зависимой ветки. **Уже запущенные** независимые дети/инструменты могут продолжаться; **новые** независимые проверки не стартуют, модель не вызывается. UI пишет «Independent checks continuing» только при фактических `child.*`; иначе «Ждёт ответа; модель не вызывается».
- Ответ принимается в очередь и применяется на безопасной границе после текущего инструмента, до следующего вызова модели. UI показывает «Will be applied after the current step», а не мгновенный результат.
- `pending_questions` в checkpoint — только список id; сами вопросы — `questions.jsonl` (append-only, atomic/fsync) в **session-dir**, не второй `checkpoint.json` и не в `.harness/cycles/<id>/`.
- Повтор **того же** ответа с тем же `id` идемпотентен (`command.ack`); другой ответ — `question_already_answered`; после stop — `question_cancelled`; после terminal — `cycle_terminal`. UI блокирует кнопку после отправки и показывает «Answered: …».
- `default` только предвыбран; auto-submit и таймаут с автоподстановкой запрещены. `Esc` не отвечает и не останавливает цикл.
- `jev_ask` никогда не показывается как вопрос владельцу.

**Карточка:**

```
┌ Question · waiting for you · 1 of 2 ───────────────────────────────┐
│ Which draft store should I use?                                    │
│ Why: the choice affects migration and offline behavior             │
│                                                                    │
│ ( ) localStorage (default)                                         │
│ ( ) IndexedDB                                                      │
│ ( ) Other: [________________________________________]              │
│                                                                    │
│ [Answer] [Stop cycle]                         Stage 2/4 · step 7   │
└────────────────────────────────────────────────────────────────────┘
```

**Поведение (единый контракт фокуса/Enter):**

- Заголовок и `why` читаются; фокус при появлении — на заголовок карточки (`<legend>`/heading), не на первый вариант и не на `Answer`: случайный `Enter` не должен отправить ответ.
- Варианты — `fieldset`/`legend` + radiogroup; `1–4` **только переводят фокус** на вариант (не выбирают, не активируют и не отправляют); `Space` (или стрелки radiogroup) делает сфокусированную опцию выбранной (`checked`); `Enter` на кнопке `Answer` или на уже `checked`-опции подтверждает именно текущую `checked`-опцию (если фокус на неотмеченной опции — сначала отмечает её и **никогда** не отправляет старый `default` на сценарии `2 + Enter`); `Tab` — по карточке; `Ctrl+Enter` — отправить свободный текст; `Esc` сворачивает немодальный вопрос в компактную строку `Question · waiting (collapsed)` с явной кнопкой `Развернуть вопрос` (фокус возвращается на кнопку разворачивания или composer) без ответа и без остановки цикла.
- Если фокус на заголовке и ничего не выбрано, `Enter` ничего не делает; `default` только визуально предвыбран и не считается «выбранным пользователем» до явного действия.
- Свободный ответ доступен всегда; если `options` нет — только текст.
- `default` только предвыбран; ничего не отправляется автоматически. Нет таймаута с автоподстановкой.
- После ответа карточка сворачивается в строку `Answered: localStorage · 12:04`, история не разрастается.
- Несколько вопросов: FIFO, один активный, остальные свёрнуты `+1 more waiting`; счётчик `Asked N` — в заголовке задачи/цикла (для root-вопросов).
- `Stop` отменяет вопрос: `question.answered {by:"stop"}`/`cancelled`, итог `partial:true`; ответ после stop — `question_cancelled`, после terminal — `cycle_terminal`; цикл не меняется.
- Вопрос не блокирует `Stop`, чтение истории, Diff и Settings.
- Вопрос всегда root; `source` в карточке — `root`. Строка субагента не получает `Ask`/`Asked N`, пока child-вопросы не разрешены протоколом.

### 4.5. Строки субагентов

```
Active 2 · Completed 1 · Root questions 1

┌ critic-general · Active · 00:01:12 · 3/4 turns · 2 findings ───────┐
│ read, search_files · inherit model · background                    │
│ Last: read src/renderer/shell/Composer.tsx                         │
│ [Stop] [Ask]  (Ask disabled: questions are root-only)             │
└────────────────────────────────────────────────────────────────────┘

┌ qa-engineer · Completed · 00:04:10 · verdict: pass ────────────────┐
│ 12 tests checked · 0 findings                                      │
│ [Open result]                                                      │
└────────────────────────────────────────────────────────────────────┘
```

- `[частично]` сейчас `RightTabbedPane`/`ProgressPills` показывают локальных «агентов» демо-треда (`ConversationPane.tsx:131-140`, `RightTabbedPane.tsx:13-27`); это не реальные сессии. В режиме цикла демо-агенты (`Design`, `Review`, `Studio`) никогда не отображаются.
- `[новое]` (`0.5 fake | 1..5 core` фазы 2.5–4 | `6 late` для `per_child_stop` и typed `findings`) строка реального субагента `SubagentRow`: `role`, `status`, `elapsed`, `turns/max_turns`, фактическая `model` (из `child.started.model`, `inherit` не скрывает модель), `read-only`, `Foreground/Background`, `findings` count, `last activity`; `asked count` не рисуется (вопросы root-only). На узком экране `< 540 px` / `≤ 445 px` чипы складываются в 2 строки с touch-целями `≥ 44 px`; падение ребёнка (`failed`) авто-раскрывает строку без кражи фокуса.
- `Active` (`Running`) — нетерминальные (queued/running/waiting/stopping); `Completed` (`Ended`) — done/failed/stopped (разделение `Running / Ended`, причём `failed`/`stopped` имеют отдельные бейджи и не попадают в счётчик успешных `Completed N`). Запросы прав субагента маршрутизируются в родительский чат с явной пометкой инициатора (`child_id`/роль).
- `Stop` — graceful; `Stopping…` до фактического `child.finished`/`stopped`; не обещать мгновенное прерывание. Per-child `stop` (`target:"child"`) — поздняя фаза `6 late` (capability `per_child_stop`); в раннем срезе кнопка `Stop` у строки субагента `disabled` с причиной «Per-child stop не поддержан», без скрытого стопа всего цикла.
- `Ask` — открыть ожидающий **root**-вопрос; у субагента в v0.0.2 pending question нет. Кнопка disabled с причиной «Questions are root-only»; это не «чат с субагентом». `Asked N` у субагента не рисуется; `Asked N` — только у задачи/цикла для root-вопросов.
- `Open result` — карточка findings: verdict, severity/location/evidence/repro/expected/actual/why/confidence, checked/not_checked. Для engine сейчас это `finish.summary/report`; типизированный `findings` — `[протокол]` поздней фазы.
- Вложенность off; foreground-роль помечается `Foreground`, background — `Background`; `maxTurns≈4` — дефолт, не потолок.
- Субагенты не видят отзывы друг друга до завершения этапа; UI не показывает чужие результаты раньше.

### 4.6. Карточка разрешения в ленте

Кратко: заголовок, причина, действие, 2–4 кнопки, `Inspect Diff`, свой ответ. Полный контракт — §7. Карточка разрешения и карточка вопроса различаются иконкой, цветом и текстом; нельзя отправлять `answer` вместо `permission`.

### 4.7. Скролл, live-регионы, производительность

- `[есть]` follow-to-bottom + «Jump to latest» (`ConversationPane.tsx:80-129`).
- `[новое]` карточка этапа/вопроса не должна выдёргивать пользователя из истории: автоскролл только если он был внизу; иначе — счётчик новых событий.
- `aria-live="polite"` для смены этапа/шага и появления вопроса; таймер — `role="timer"`, не assertive; `aria-busy` на ленте во время running.
- Длинная лента: не рендерить тысячи строк; ограничить/виртуализировать activity и diff (существующий diff уже страничный: 120 строк/32 файла, `StudioDiffViewer.tsx:9`), а сворачивание завершённых read-only tool-вызовов вести инкрементально через `GroupTree` с сохранением стабильного ключа `(agent, stage_id ?? "main", first_seq)` без пересчёта всей ленты на каждый шаг и без сброса раскрытых групп при `replay + live` (`cycle.follow`) или подгрузке страниц. `[новое]`
- Один шаг не должен перерисовывать весь sidebar; счётчики обновляются точечно.

---

## 5. Composer

### 5.1. Схема

```
┌ Composer ───────────────────────────────────────────────────────────┐
│ Message…                                                            │
│                                                                     │
│ [+ Cycle] [read-only | ask | full] [model v] [ctx 12]      [Stop] ↑ │
└─────────────────────────────────────────────────────────────────────┘
```

`+` меню:

```
┌ + ─────────────────────────────────┐
│ Project: harness-app               │
│ Cycle…                    (new)    │
│ Subagent…                 (new)    │
│ View changes                       │
│ Open example thread                │
│ Export transcript                  │
│ Local QA review                    │
└────────────────────────────────────┘
```

### 5.2. Текст

- `[есть]` textarea, авто-высота, лимит 20 000 символов, счётчик превышения, `Enter` — отправить, `Shift+Enter` — перенос, IME-safe (`Composer.tsx:15,25-33,43-45`).
- `[новое]` парсер фраз запуска цикла (`вруби цикл`, `работай 2 часа над этим`, `продолжай проверять черновики`) имеет явный приоритет над QA-сменой (`parseShiftCommand` в `shift.ts:34-43` с `MAX_OBJECTIVE_LENGTH=120`) и единым лимитом `goal` `1..20 000` символов (пути/ссылки допустимы как часть формулировки, но не как единственное содержание); при активном `FakeCycleTransport` или реальном sidecar `quality.requestCommand` (`Composer.tsx:27`) и `setTimeout(1300)` (`conversations.ts:89`) отключаются флагом режима цикла.
- `[новое]` draft хранится на задачу; переключение задач не теряет текст; `useBeforeLeave` предупреждает о несохранённом (`studio.tsx:54`).
- Пустой/пробельный ввод — кнопка disabled; слишком длинный — ошибка `role=status`, отправка disabled.
- Плейсхолдер зависит от состояния: обычный / running (steer) / waiting question (подсказка ответить) / остановлен.
- Вложения не описаны в пакете v0.0.2; не показывать неработающую кнопку без отдельного решения.

### 5.3. `+` меню

- `[есть]` пункты: предпросмотр изменений, пример треда, экспорт, QA-проверка (`Composer.tsx:48-58`).
- `[новое]` `Cycle…` открывает карточку запуска; `Subagent…` открывает выбор роли; оба доступны и из палитры.
- Пункты, требующие движка, disabled с причиной, если движок недоступен; не прятать молча.
- Клавиатура: `Enter`/`Space` открыть, стрелки, `Esc` закрыть и вернуть фокус на `+`; клик вне закрывает.
- Меню не должно перекрывать карточку вопроса/разрешения; z-index ниже модальных окон.

### 5.4. Выбор модели

- `[частично]` сейчас `<select>` с `Local review`/`Local notes`; подпись «провайдер не вызывается» (`Composer.tsx:62-64`).
- `[новое]` реальный список моделей: группировка по провайдеру, ID модели, статус доступности, `Manage models…` → Settings → Model.
- Выбор модели на задачу; `inherit` — только для субагентов, не для основного composer.
- Модель недоступна (нет ключа/провайдера) — disabled + причина; не подменять молча.
- Смена модели во время цикла — только с подтверждением и на безопасной границе; при переходе на модель с меньшим окном предварительно срабатывает `Context Window Guard` (проверка занятого объёма с учётом резерва вывода и предложение сжать контекст); уже начатый этап не меняется без явного решения (`FUNCTIONAL.md §7`).
- Клавиатура: нативный select или combobox с `aria-activedescendant`; не терять фокус.

### 5.5. Выбор разрешений

**Enum (канон):** wire `read_only | ask | full` (`PROTOCOL.md §4.1`, `CLIENT-ARCH §14.2`); UI-label для `read_only` — `read-only`. Это машинные значения, они не переводятся и не сравниваются как локализованная строка.

- `[новое]` сегмент `read-only | ask | full`, по умолчанию `ask`; `full` требует явного подтверждения с текстом риска.
- `read_only` — только чтение; `write`/`spawn` запрещены; сеть — только после network-gate.
- `ask` — каждое не-read действие спрашивает; жёсткий пол `danger/secret` всегда.
- `full` — рутина без вопросов; `danger/secret`, выход за папку, сеть, установка, платежи всё равно спрашивают. `full` не использует `never`.
- `never` никогда не показывается и не принимается из UI; unknown — fail-closed.
- Селектор disabled, если движок не отдаёт режимы; показывать `Not connected`, не `Local` и не имитировать переключение. Сейчас `permissionMode: t("Local","Локально")` (`studio.tsx:126`) — это **локализованная заглушка, не enum** и не режим; отправлять её как `permission` нельзя.
- Смена режима — на задачу/цикл; проект может задавать default. Статус режима виден в header и composer; **во время активного цикла** (`starting|running|waiting_*|stopping|recovering`) селектор прав заблокирован с пояснением (смена прав на лету без остановки/нового цикла запрещена — исключает тихую эскалацию mid-cycle). В Settings/Usage показывается то же машинное значение, не переведённая строка.
- `[протокол]` bridge/sidecar принимают `permission` и применяют allowlist; UI не отправляет «engine-режим» (`careful/ultra`) и не строит argv.

### 5.6. Send / Steer / Stop

- `[есть]` при running кнопка называется «Steer/Уточнить», Stop рядом (`Composer.tsx:40,66-70`); текущая студия лишь добавляет сообщение в демо-тред.
- `[новое]` при реальном цикле: Send создаёт задачу/цикл; Steer ставит сообщение в очередь и применяет на границе; UI показывает «Queued for the next safe step» и `steer.applied` → «Applied at step N».
- **Один Stop.** Composer, header-статус, sidebar и global Stop отправляют один `cycle.stop`; Stop не открывает `PermissionCard` и не спрашивает «разрешение» на остановку. Подтверждение — только у «Стоп всех» (поздняя фаза, `stop_all`) и у hard kill.
- **Ранний срез v0.0.2:** Stop только `graceful` — новые шаги/вызовы модели не начинаются, текущий инструмент дорабатывает, пишется checkpoint, terminal `stopped partial:true`. UI не предлагает «прервать сейчас» и не обещает мгновенность.
- **Поздняя фаза v0.0.2 (capability `interrupt`):** явный диалог «Дождаться безопасного шага (по умолчанию) / Прервать сейчас (риск)». Interrupt — best effort: `aborted`/`effect` (`none|applied|unknown`) и `stop.deferred`, если tool не прерываем; hard kill — `crashed`, не success. Без capability диалог/опция скрыты, а не disabled-обманка.
- `Stopping…` блокирует повторный Stop; после `stopped` composer снова Send. Повторный Stop идемпотентен; после terminal — no-op.
- Если движок не отвечает, Stop остаётся доступным, но показывает «Stop requested; waiting for the engine»; локальный Stop никогда не исчезает при переходе в другую папку.
- **Global Stop** — поздняя фаза: `↻ N` и список циклов из любой папки, `Стоп всех` с подтверждением; ранний срез — только локальный Stop текущего цикла. UI не рисует глобальный badge, если `stop_all` нет.

### 5.7. Состояния и ошибки composer

| Состояние | UI |
|---|---|
| Пустой | Send disabled; подсказка |
| Too long | счётчик, `aria-invalid`, Send disabled |
| Нет папки | можно писать; цикл требует папку — карточка запуска объясняет |
| Нет модели/ключа | Send disabled или карточка «Настройте модель»; без фейкового ответа |
| Движок недоступен | Send/Stop disabled с причиной; «Retry connection» |
| Running | Steer + Stop; счётчик очереди |
| Waiting question | подсказка «Ответьте на вопрос»; Send не блокируется, но предупреждает |
| Waiting permission | подсказка «Нужно разрешение»; Send не блокируется |
| Offline/fake | честный бейдж; не выдавать за реальный провайдер |

---

## 6. Правая панель (Inspector)

### 6.1. Вкладки

| Вкладка | Содержимое | Статус |
|---|---|---|
| `Diff` | файлы, unified/split, фильтр, apply/rollback | `[частично]` |
| `Stages` | список этапов, активный, итог, переход к шагу | `[новое]` |
| `Subagents` | Active/Completed, Stop/Ask, результаты | `[частично]` (Swarm — макет) |
| `Usage` | токены/стоимость по задаче/этапу/роли | `[новое]` |
| `Nodes` | локальная диагностика, без сети | `[есть]` `Nodes` |

Существующие `Swarm`/`Plan`/`agent:<name>` переиспользуются как основа для `Subagents`/`Stages`/детали роли, но не выдаются за реальные данные.

### 6.2. Поведение

- `[есть]` вкладки с roving tabindex, `ArrowLeft/Right/Home/End`, `Delete` закрывает, `X` закрывает, `Ctrl+J` toggle (`RightTabbedPane.tsx:152-189`, `StudioShell.tsx:120`).
- `[новое]` открытие этапа из карточки: `Open stage` → вкладка `Stages`, выбранный этап; Diff — `Show diff` → `Diff` с выбранными файлами.
- На узком экране инспектор — overlay; после закрытия фокус возвращается на кнопку, открывшую его; фон `inert`.
- Пустые состояния: «Нет этапов», «Нет субагентов», «Нет изменений», «Нет данных usage»; не показывать пустые таблицы.
- Ошибка загрузки вкладки — локальная ошибка + Retry, не ломать чат.

---

## 7. Permissions

### 7.1. Модель

- UI-режимы: wire `read_only`, `ask`, `full`; UI-label `read-only`, `ask`, `full`. Engine-режимы (`ultra/careful/...`) не показываются как пользовательские; `Local`/`Локально` — не режим.
- `read_only` → `careful` + allowlist без `write`/`spawn`; `ask` → `careful`; `full` → `ultra`. `never` не используется; unknown fail-closed.
- Жёсткий пол: `danger/secret` всегда требует подтверждения, независимо от режима.
- Сеть — отдельное разрешение (`network-gate`), не «read-only». До gate сетевые действия в цикле выключены.
- Скилл/промпт/субагент не повышают права; права субагента — пересечение роли и режима.

### 7.2. Карточка

```
┌ Permission · write ────────────────────────────────────────────────┐
│ Нужно разрешение изменить `src/renderer/shell/Composer.tsx`        │
│ Why: the agent wants to apply a 12-line patch                      │
│                                                                    │
│ [1 Allow once] [2 Allow for session] [3 Allow for project]         │
│ [4 Deny] [5 / D Inspect Diff]                                      │
│ [Свой ответ…]                                             [Send]   │
│ В карточке: 1–4 — перевести фокус на кнопку, 5/D — diff, Enter —   │
│ нажать выбранную; цифра сама ничего не разрешает                   │
└────────────────────────────────────────────────────────────────────┘
```

- `[частично]` сейчас `PermissionCard` умеет Allow/Inspect/Deny/alternative, `1–4` (1=Allow, 2=Inspect, 3=Deny, 4=alternative), фокус на группе, не на Allow (`PermissionCard.tsx:8-53`). Это основа, но не целевые scope-кнопки.
- **Фокус/Enter и единый lock (канон):** при появлении фокус на `role=group`/заголовке, не на `Allow`; `1–4` только переводят фокус на кнопки (не активируют и не разрешают), `5` или `D` фокусирует/открывает `Inspect Diff`, `Enter` нажимает сфокусированную кнопку; `Esc` не отвечает; свободный ответ — `Ctrl+Enter`. Случайный `Enter` на группе не должен разрешать действие. Клавиатура и клики делят один lock на активный `permission_id` (отозванный или заменённый запрос не принимает запоздалый ответ).
- `[новое]` scope-кнопки `Allow once/session/project`; `allow_project` требует явного подтверждения при включении, имеет TTL, хранится в app-data (управление/сброс в Settings → General/Data) и поддерживает группировку однотипных запросов для защиты от approval fatigue (`D22`). Для `danger/secret/outside/network/payment` scope-кнопки `2`/`3` скрыты/disabled (клавиши `2`/`3` неактивны, только `1` Allow once, `4` Deny, `5/D` Inspect Diff и свой ответ). Нумерация: `1` once, `2` session, `3` project, `4` deny, `5/D` Inspect Diff.
- `[протокол]` scope передаётся в bridge/sidecar как `allow_once|allow_session|allow_project|deny` (с optional `note` при `deny` для «Своего ответа»); текущий `confirm` — bool.
- `Inspect Diff` открывает Diff с выбранным файлом; после ответа карточка сворачивается в строку «Выбрано: …».
- `Deny` не запускает действие; альтернативный текст («Свой ответ») отправляет отказ с пояснением (`deny` + `note`/steer), не скрытое разрешение (`PermissionCard.tsx:19-23`).
- Критическое разрешение блокирует только зависимую ветку; глобальный статус `Ждёт решения`; независимые проверки продолжаются.
- Очередь разрешений: одно активное, остальные `+N`; не терять при переключении задач.
- **Только агентские/хост-разрешения.** `PermissionCard` не используется для «Остановить пример», «Отвязать папку», «Сохранить профиль»; для действий владельца — отдельный `ConfirmDialog` с нейтральным заголовком, без «Permission requested» и без `Allow`/`Deny`. `WorkspaceApproval` (host-approval) остаётся отдельным потоком и не маскируется под локальное действие владельца. Сейчас `studio.tsx:96,105,114` используют ту же карточку для owner-действий — это дефект семантики.
- `[новое]` audit: кто/что/когда/scope — в Settings → Data.

### 7.3. Различие question и permission

| | Question (`ask_user`) | Permission (`confirm`) |
|---|---|---|
| Смысл | выбор курса/уточнение | разрешение действия |
| Варианты | 2–4 + свободный текст | once/session/project/deny |
| Влияние | зависимая ветка ждёт | действие блокируется до ответа |
| Права | не даёт | даёт/не даёт на действие |
| Событие | `question` | approval/confirm |
| Карточка | «Question» / `?` | «Permission» / щит |
| Ответ | `answer` | allow/deny + scope |

### 7.4. Состояния

- Pending, answered (collapsed), denied, expired, cancelled by stop, conflict (файл изменился), audit error.
- После `deny` — действие не выполнено; агент получает отказ и может предложить альтернативу; без бесконечного повтора.
- Нет прав/движка — карточка с причиной и кнопкой смены режима; цикл не обходит.
- `full` — предупреждение при выборе; в карточке всё равно видно, что именно разрешается.

---

## 8. Diff и файлы

### 8.1. Что есть

- `StudioDiffViewer`: unified/split, фильтр по пути, пагинация, выбор файлов, apply/rollback для example/staging, конфликтный статус, комментарии к строкам (`StudioDiffViewer.tsx:9,79-133,158-236,249-290`).
- `DiffViewer` (legacy) — простой список; не основной.
- `ConversationPane` показывает change summary `N files changed`, `+/-`, rollback (`ConversationPane.tsx:56-79`).

### 8.2. Целевое для цикла

- Источник diff: снимок цикла (`base hash`) vs рабочая папка (`result hash`); манифест — `.harness/cycles/<id>/`, checkpoint — session-dir.
- Показывать: файл, статус (added/modified/deleted/renamed/conflict), `+/-`, unified diff; бинарные — «binary», без фейкового текста.
- **Визуальный Rewind Timeline (`0.5 fake | 1..5 core (фазы 1, 3–4) | 6 late (per-write)`):** в `Inspector → Diff` над списком файлов отображается таймлайн durable-точек восстановления от `base`-снимка до последнего `checkpoint`. В фазах `1..5 core` таймлайн ограничен 2 точками (`base` vs `current` / `result`, т.к. промежуточных файловых снимков нет); гранулярные промежуточные точки (`step N`, `ts`, `stage_id?`, `target_write_seq` из `writes.jsonl`) относятся к **`6 late`** (`checkpoint-per-write`/`stage`) и эмулируются в `0.5 fake`. На `< 540 px` таймлайн строится вертикальным списком с `aria-current="step"`. Просмотр `Diff` и `Timeline` остаётся открытым во время цикла; после `crashed` последняя durable-точка помечается `partial`.
- Конфликт: клик по точке на таймлайне вызывает read-only `cycle.rollbackPreview` и раскладывает файлы в 3-way предпросмотр `Safe` (`current_hash == result_hash`), `Unsafe` (внешняя правка или несовпадение хэша; обязателен выбор `keep_current | revert_agent`) и `Ignored` (`.env`, ключи, `.git`, `node_modules`, symlink, shell-изменения — не откатываются, с явной причиной на каждый файл и предупреждением о неполноте отката) (`FUNCTIONAL.md §5`; в отличие от текущего `StudioDiffViewer.tsx:175`, где `conflict` просто отключает чекбокс без 3-way выбора). Нельзя откатить вслепую.
- Откат (`Rollback` через `cycle.rollback`): строго `disabled` (с причиной), пока цикл активен или ждёт (`starting|running|waiting_user|waiting_permission|waiting_plan|waiting_children|stopping|recovering`), в режиме `read_only` (файлы цикла вне workspace) и при неразрешённых `Unsafe`; path traversal/symlink в `resolutions` отвергается (`forbidden`). Подтверждается через `ConfirmDialog` (не `PermissionCard`) с возвратом фокуса на кнопку `Rollback`; выполняется только если текущий hash = result hash; иначе конфликт. Созданные/удалённые файлы — по hash; иначе конфликт.
- Исключения снимка (`.env`, ключи, `.git`, `node_modules`, symlink, ignored) видны; если исключение делает откат неполным — предупреждение.
- Если снимок недоступен: только `Only diff`/отмена, без записи.
- В живой папке цикла (`diffOrigin === "cycle"`) кнопки `Apply selected` **нет** (цикл пишет напрямую в живую папку); `Apply selected` остаётся только для `example|staging` (`StudioDiffViewer.tsx:161`). `Rollback` требует отдельного `ConfirmDialog`; выбранные пути не теряются при фильтре (существующее правило `hiddenSelections`).
- Diff этапа: `Show diff` из карточки этапа открывает файлы этапа; итог цикла — все файлы.
- **Hunk-комментарии в Diff (`0.5 fake | 4 real UI`):** клик по строке или заголовку хунка `@@` (кнопки `@@` делаются интерактивными вместо `StudioDiffViewer.tsx:100,121,126`) открывает inline-форму «Исправь этот кусок» (без слепого `autoFocus`) с префиксом `rel_path:L<start>-L<end>` и цитатой (`≤ 500` симв., проходящей через host `redact()` + `safeRelPath`, без абсолютных путей и секретов; бинарные файлы — «binary — недоступно», пути из `secret_paths`/`.env`/`.git` заблокированы). Два явных действия: **«В черновик»** (дополняет composer / `CycleLauncherCard` без запуска цикла, поддерживая квоту заметок и счётчик «N правок ждут отправки») и **«Отправить Steer»** (активно **строго при `cycle.state === "running"`**, не при `waiting_*`; вызывает `cycle.steer { kind: "note", text }` `≤ 4000` симв., очищает inline-черновик **только после `ok: true`**, не теряя текст при `steer_queue_full`/`cycle_terminal`, и показывает `Queued for the next safe step` → `steer.applied`). При смене `result_hash` старый фрагмент помечается предупреждением `stale hunk` и не применяется вслепую; фильтр/пагинация не теряют набранные комментарии; `Esc` закрывает только inline-форму и возвращает фокус на кнопку строки/`@@`, не закрывая весь Inspector (`StudioShell.tsx:124`).

### 8.3. Схема

```
┌ Diff & Sync ────────────────────────────────────────────────────────┐
│ [Unified | Split] [Filter path] [Preview] [Open patch]             │
│ Timeline: (o) base ── (•) step 4 [aria-current] ── (*) current      │
│ Snapshot: cycle c1 · base 4f2a… · result 91bc…                     │
│                                                                    │
│ [x] src/renderer/shell/Composer.tsx   Modified   +12 −3   [Safe]   │
│     @@ -10,6 +10,8 @@ ...   [Исправь этот кусок]                    │
│     └─ [rel_path:L10-L18 + цитата (redacted)] [В черновик] [Steer] │
│ [ ] src/renderer/styles/app.css       Conflict [Unsafe: keep/revert]│
│ [ ] .env                              Ignored  (excluded secret)   │
│                                                                    │
│ [Rollback (disabled while running/read_only/unsafe)]               │
└────────────────────────────────────────────────────────────────────┘
```

### 8.4. Состояния

- Нет снимка / нет изменений / preview-кандидаты / staging / conflict / applied / rolled back / partial (excluded files) / large file / binary / error.
- `diffOrigin` уже различает `none/example/patch/preview/staging` (`studio/types.ts:27`); добавить cycle-происхождение `[новое]`.
- Diff не должен блокировать Stop и карточку вопроса.

---

## 9. Usage

### 9.1. Что есть

- `UsageBudgetSection`: количество диалогов, сообщений, папок; топ-5 по сообщениям; честно написано «расходы не подсчитываются» (`UsageBudgetSection.tsx:8-43`).
- Composer показывает число сообщений в контексте, не токены (`Composer.tsx:61`).

### 9.2. Целевое

- **Панель Usage & Cost (`0.5 fake | 1..5 core` фазы 3–5):**
  - Метрики: `input`, `output`, `cached` tokens, **Cache hit rate** = `cached / (input + cached)` (при `input + cached == 0` или отсутствии `cached_tokens` выводится `n/a`, никогда не `0%`), модель, длительность, стоимость по задаче/этапу (только при capability `stage`)/субагенту/ревьюеру (`reviewer` под gate `DECISIONS.md §6 D11`); итог за период.
  - Источник — usage-события провайдера (`[P0 OPEN]`: синхронизация wire-полей `usage` и `budget.warning`/`limits.update` в `PROTOCOL.md §4–5` до фаз 4+). Обязательный ярлык источника: `provider` | `estimated` (по таблице цен) | `Not tracked` (не выдумывать стоимость).
  - В `0.5 fake` детерминированные значения помечаются префиксом `Fake ·` / `Демо-ядро (не реальный расход)` и постоянным бейджем `Fake core`, не затирая реальные локальные счётчики диалогов в `Settings → Usage` (`UsageBudgetSection.tsx`).
  - Бюджет: лимит на задачу/период; на `80%` — неблокирующий баннер `budget.warning` (`role="status"`), на `100%` — `budget_exceeded` с checkpoint; при `Not tracked` и «до стопа» до `Start` предлагается выбор fallback-лимита (`steps`/`minutes`) **или** явное подтверждение запуска без учёта токенов (`DESIGN.md §3`).
  - Где показывать: header-чип, вкладка Inspector `Usage`, Settings → Usage; не дублировать тяжёлые графики в чате. На `< 540 px` таблицы сворачиваются в карточки с `overflow-wrap: anywhere` без горизонтального скролла.
  - Субагенты и ревьюер — отдельные строки; `inherit` резолвится в фактический `model_id` (не скрывает модель).
  - Состояния: no data, loading, partial (не все провайдеры), error, local/fake.

### 9.3. Схема

```
┌ Usage · this task (Fake · / provider / estimated) ──────────────────┐
│ Tokens: 12.4k in · 3.1k out · 1.2k cached (Hit: 8.8% / n/a) · 12:10 │
│ Cost: $0.04 estimated (pricing table) · Budget: $2.00               │
│                                                                     │
│ root/lead       gpt-x     8.1k in   2.0k out   $0.03                │
│ critic-general  gpt-y     2.3k in   0.6k out   $0.01                │
│ reviewer (D11)  gpt-z     2.0k in   0.5k out   $0.00                │
└─────────────────────────────────────────────────────────────────────┘
```

---

## 10. Settings

### 10.1. Shell

```
┌ Settings & Ops ─────────────────────────────────────────────── [Esc]│
│ ┌────────────────┬───────────────────────────────────────────────┐ │
│ │ General        │ Model                                         │ │
│ │ Appearance     │ Provider: ...                                 │ │
│ │ Model          │ Default model: ...                            │ │
│ │ Subagents      │ Reviewer model: ...                           │ │
│ │ Skills         │ Subagent default: inherit                     │ │
│ │ Commands       │                                               │ │
│ │ Hooks          │ [Save] [Cancel]                               │ │
│ │ MCP            │                                               │ │
│ │ Usage          │                                               │ │
│ │ Data           │                                               │ │
│ └────────────────┴───────────────────────────────────────────────┘ │
└────────────────────────────────────────────────────────────────────┘
```

- `[есть]` `SettingsView`: `<dialog>`, группы, roving tabs, `Esc`, focus trap, возврат фокуса, узкий horizontal rail < 540 px (`SettingsView.tsx:55-152`, `:35-41`); CSS-компактность — `@media (max-width:660px)` (`settings.css:133`).
- **Канонический список 10 разделов:** General, Appearance, Model, Subagents, Skills, Commands, Hooks, MCP, Usage, Data. Он синхронизирован с `PLAN.md` фазой 0.5, `README.md`, `SCOPE.md` и `DESIGN.md §8`; Data обязательна для клиента и не теряется.
- **Текущая IA (факт, перенос в целевые 10 разделов):** Appearance, Workspaces & SSH, Desktop Resources, Models & Policy, Plan & Conductor, Asks & Approvals, Nodes & Doctor, Usage & Budget, Intel & Findings, Catalog (`SettingsView.tsx:22-33`). Совпадают по смыслу Appearance/Model/Usage; остальные переносятся без потерь (`C-UX-116`): `Workspaces & SSH`, `Desktop Resources`, `Nodes & Doctor`, `Asks & Approvals` → `General`; `Plan & Conductor` → `Model` (политика исполнения/режимы); `Intel & Findings` и `Catalog` → `Data` (и профильные каталоги `Subagents`/`Skills`/`Commands`); новые Subagents/Skills/Commands/Hooks/MCP/Data — `[новое]`.
- Целевые 10 разделов обязательны; дополнительные диагностические страницы не должны вытеснять их.
- Каждый раздел — прямой URL/состояние `settings.<section>` для палитры и тестов; `Ctrl+,` открывает Settings, по умолчанию — General (статус движка); текущий `openSettings()` открывает `appearance` (`studio.tsx:125`) — это существующее поведение, не целевое.
- Dirty guard: `Save`/`Cancel` для форм; appearance применяется сразу (существующее); опасные изменения — подтверждение.
- Секреты никогда не отображаются: только статус `Configured`, маска, write-only поле.
- Узкий экран: CSS compact при ≤660, horizontal rail при ≤540; контент одной колонкой, без горизонтального скролла.

### 10.2. General

- **Engine:** статус (`Fake core`, `Local engine`, `Offline`, `Error`), версия, путь sidecar, `Retry connection`, `View logs` (без секретов).
- **Workspace:** привязанные папки, выбрать/отвязать, папка по умолчанию; SSH-профиль (существующий `WorkspacesSection`).
- **Snapshots:** список исключений, лимит объёма, `.gitignore` статус; предупреждение о неполном откате.
- **Approvals:** default `ask`, scope defaults, network gate, «danger/secret всегда спрашивать».
- **Resources:** tasks/memory/CPU (существующий `ResourcesSection`).
- **Diagnostics:** app info, doctor, bridge status, copy diagnostics (существующий `NodesOpsSection`, read-only).
- **Notifications:** in-app toggles; системные уведомления — не обещать в v0.0.2.

### 10.3. Appearance

- `[есть]` язык EN/RU, 5 тем (system/zai-dark/dark/light/zai-light), шрифт UI/кода 12–18, preview (`AppearanceSection.tsx:6-58`; `preferences.ts`).
- `[новое]` опционально: плотность, reduced motion override; не ломать существующие токены.
- Язык меняет только интерфейс, не контент; сохраняется.

### 10.4. Model

- `[частично]` сейчас выбор одной локальной модели и отображение локализованной строки `permissionMode` (`ModelsPolicySection.tsx:90-93`); это не enum и не настройка режима.
- `[новое]` провайдеры: имя, статус ключа (Configured/Missing), число моделей, последняя проверка; ключ не показывать.
- Default model; reviewer model; subagent default `inherit`; per-role override — ссылка на Subagents.
- Routing: per-invocation > role > project > main; объяснить в интерфейсе.
- Execution policy (`Plan & Conductor`) — переносится сюда в раздел `Model` (политика исполнения и маршрутизация, `C-UX-063`); не терять существующую страницу.
- Модель недоступна — disabled с причиной; не подменять.
- Стоимость/лимиты — ссылка на Usage.

### 10.5. Subagents

- Список: role, description, tools, model, read-only, background, `can_ask_user`, статус.
- Кнопка `+ New`; пустое состояние.
- Редактор: name, description, system prompt, allowed tools (реальные имена действий), model (`inherit` или конкретная), `Inject AGENTS.md`, `Read-only`, `Background`, `Max turns` (default 4), `Can spawn` (off), `Can ask user`, `Output` (`findings|text`), Save/Cancel/Delete.
- Валидация: уникальное имя, prompt не пуст, read-only не даёт write, critic/client `can_ask_user=false` (поле disabled и объяснено), удаление — подтверждение. В v0.0.2 `can_ask_user:true` только у основного агента/root; child-вопросы не включаются.
- `[новое]` полный редактор как в ZCode; в текущем UI его нет. `[протокол]` `roles/local/*.md` + registry.
- Не выдавать существующие файлы ролей за подключённый редактор.

### 10.6. Skills

- Список: name, description, source/scope, enabled, last used, allowed-tools (информационно; не права).
- Детали: prompt/README preview, path, sha256, scope; enable/disable; `Open folder`.
- `[новое]`; в v0.0.2 skills — opt-in/декларации, не marketplace.
- Состояния: empty, invalid skill, disabled, error; не показывать «installed», если не подключено.

### 10.7. Commands

- Список: name/alias, description, source (built-in/project/user), enabled, scope.
- Детали/редактор: prompt/шаблон, допустимые инструменты, `Run in` (task/cycle), Save/Delete.
- Слэш-команды в composer: `/cycle`, `/subagent`, `/stop`, `/settings`, `/diff` — минимальный набор; произвольный shell не в v0.0.2.
- `[новое]`; палитра уже умеет действия, но страницы Commands нет.
- Ошибка команды — notice, не фейковый успех.

### 10.8. Hooks

- 10–12 событий: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `PermissionRequest`, `PermissionDenied`, `Stop`, `SubagentStart`, `SubagentStop`, `PreCompact`, `SessionEnd`.
- Поля: name, event, matcher, command/HTTP (если поддерживается), timeout, `onError` (block/warn), scope, enabled, trust (sha256).
- Trust: предупреждение при изменении; не авто-доверять; hook не отменяет deny/ask.
- `[новое]`; текущий engine — 4 события, UI нет.
- Тест/dry-run — только если протокол поддерживает; иначе скрыть.

### 10.9. MCP

- Список серверов: name, transport (stdio/http), status (connected/error/disabled), tools count, last error, scope.
- Добавление: name, transport, command/args или URL, env (write-only), scope project/user, `Test connection`.
- Инструменты: список, permission (ask/allow/deny), enabled; опасные — всегда ask.
- Секреты: не показывать, не экспортировать; маска.
- `[новое]`; в текущем renderer/MCP нет; UI на fake-core обязан показывать `Not connected`, не выдумывать tool list.
- Ошибка сервера — статус и Retry; не ломать чат.

### 10.10. Usage

- См. §9; страница Settings — агрегаты, бюджет, провайдеры. Экспорт CSV — только если реализован; не обещать.
- Честно: `Not tracked` при отсутствии данных.

### 10.11. Data

- **Sessions:** список задач/сессий, размер, дата, путь session-dir; открыть папку.
- **Snapshots:** `.harness/cycles/<id>/`, размер, исключения, удалить; не удалять активный цикл без подтверждения.
- **Checkpoints:** последний checkpoint, шаг, `Resume`; не второй checkpoint.
- **Transcripts:** экспорт Markdown/JSON? Только существующий transcript export; не обещать новые форматы.
- **Logs:** путь, открыть, очистить; без секретов.
- **Permissions audit & Intel/Catalog:** история разрешений/scope (read-only), перенесённые сводки `Intel & Findings` и каталожные метаданные `Catalog` (без дублирования профильных `Subagents`/`Skills`/`Commands`).
- **Retention:** срок хранения, авто-удаление; по умолчанию не агрессивное; подтверждение.
- **Reset:** сброс настроек/локальных данных с двойным подтверждением; не трогать файлы проекта.
- `[новое]`; текущей страницы нет.

### 10.12. Общие состояния Settings

- Loading: skeleton, не пустая форма.
- Error: сообщение + Retry; форма не теряет введённое.
- Empty: CTA добавить/выбрать.
- Unsaved: индикатор, `Cancel` подтверждает потерю; `Esc` не теряет молча.
- Saved: notice, фокус остаётся.
- Permission denied: поле/кнопка disabled с причиной.
- Секреты: только write-only; после сохранения — маска.
- Узкий экран: rail горизонтальный; контент одной колонкой; без горизонтального скролла.

---

## 11. Пустые, ошибочные и медленные состояния

### 11.1. Матрица

| Состояние | Chat | Sidebar | Composer | Inspector | Settings |
|---|---|---|---|---|---|
| Loading | skeleton/「Connecting…」 | skeleton | disabled + reason | skeleton | skeleton |
| Empty | greeting + CTA | no projects/tasks | enabled if task | empty card | empty CTA |
| Error | error card + Retry/Stop | error row + Retry | disabled | local error | error + Retry |
| Slow | 「Still working」+ elapsed | spinner on task | Steer enabled | loading | loading |
| Offline/fake | honest badge | footer status | fake-safe | demo data label | status |
| Waiting question | question card | `?` badge | hint | question detail | — |
| Waiting permission | permission card | shield badge | hint | diff | — |
| Conflict | conflict card | `!` | enabled | 3-way diff | — |
| Recovered | banner + diff | task status | enabled | diff | — |
| Stopped | summary | stopped badge | Send | last diff | — |
| Completed | summary | completed | Send | final diff | — |

### 11.2. Медленные состояния

- До 300 ms — без спиннера, чтобы не мигать.
- 300 ms–8 s — «Working…» + elapsed; `aria-live` не на каждый тик.
- 8–30 s — «Still working · 12s» + «What is it doing?»; Stop доступен.
- > 30 s — «Long step» + последнее действие/субагент; не выдумывать прогресс.
- Нет событий > 60 s — предупреждение «Движок не присылает события» + Stop/Retry; не выдавать за работу.
- Провайдер: до 3 повторов с backoff, затем пауза с checkpoint и причиной (`FUNCTIONAL.md §11`); UI показывает попытку 1/3, 2/3, 3/3.
- Модель «зависла» — Stop остаётся; не блокировать Settings/Diff.

### 11.3. Ошибки

| Ошибка | UI |
|---|---|
| Нет движка/sidecar | header `Error`, composer disabled, `Retry connection`, без фейкового ответа |
| Нет ключа/модели | карточка «Настройте Model», ссылка Settings, Send disabled |
| Bridge deny/contract | notice «Операция запрещена контрактом», без retry-цикла |
| Папка недоступна | task banner, `Choose folder again`; файлы не трогать |
| Snapshot fail | launch card error, `Only diff` / Cancel |
| Conflict | 3-way card; Apply/Rollback disabled до выбора |
| Permission denied | карточка «Отказано», dependent branch stops/pauses |
| Provider error | attempt N/3, pause, checkpoint, Stop |
| Subagent crash | row `Failed`, partial result, Stop/Open |
| Hook block | tool card «Blocked by hook <name>», reason; не выполнять |
| MCP disconnected | settings status + tool unavailable; не выдумывать |
| Skill invalid | settings error; не подмешивать |
| Usage unavailable | `Not tracked`; не рисовать нули как факт |
| Export fail | notice + Retry; не терять данные |
| Question invalid/expired | card error, keep pending/allow cancel; `question_not_found`/`question_cancelled` — код в деталях |
| Question after stop/terminal | `question_cancelled`/`cycle_terminal`; карточка не отправляется повторно |
| Stage missing | fallback step-only + honest banner; не рисовать N/M |
| Stop deferred (late interrupt) | «Interrupt невозможен для текущего tool; будет graceful»; не выдавать за прерванный шаг |
| Hard kill / close timeout | state `crashed`, wire reason `window_close` для close; `closing_timeout` — UI-ярлык; last checkpoint; не «пауза» и не success |

### 11.4. Восстановление

- **Graceful close:** `close`/`before-quit` (и Tauri `CloseRequested`/`ExitRequested`) → `cycle.stopAll(graceful)` → ожидание checkpoint + kill `-pgid` в едином бюджете **≤5 с** (`5000 мс`, `SECURITY-BLOCKERS.md §1 B7`, `FUNCTIONAL.md §10`) → `app.exit(0)`. Следующий запуск: баннер «Остановлено при закрытии; checkpoint шаг N» + diff + явный `Resume`.
- **Close timeout:** checkpoint не успел → state `crashed`, wire reason `window_close`; `closing_timeout` — внутренний/UI-ярлык, не новое protocol-поле. Не `stopped` и не «пауза»; UI «Закрытие не подтверждено; последняя точка — шаг N».
- **Crash sidecar:** `crashed`, `partial:true`, `last_checkpoint`; баннер «Связь с циклом потеряна; шаги после checkpoint могли выполниться частично», кнопки `Проверить diff` / `Продолжить с шага N` / `Закрыть`.
- **Crash host:** sidecar получает EOF и делает graceful stop + checkpoint; registry может остаться `running` — на старте `recovering`/`crashed`, stale PID не убивается.
- `Resume` всегда явный (`cycle.start(mode:"resume")`), не автоматический; `cycle resumed` показывает stage/pending question. Нет checkpoint/повреждён — `checkpoint_unreadable`, resume запрещён.
- `paused` как отдельное состояние в v0.0.2 не обещается; `stopped`/`crashed`/`recovered` различаются текстом. Восстановление не запускает новые правки автоматически; сначала diff.

### 11.5. Уведомления

- In-app notice для: вопроса, разрешения, завершения, ошибки, восстановления.
- Очередь: несколько вопросов — badge, не спамить тостами.
- Системные OS-уведомления (`D5` закрыт 2026-12-01): включаются только когда окно в фоне / не в фокусе; в активном окне — только in-app notice.
- `aria-live` для важных, но не для каждого шага.

---

## 12. EN/RU

### 12.1. Механика

- `[есть]` `LanguageProvider`, `t(en, ru)`, `localStorage` `harness.studio.language.v1`, `document.documentElement.lang`, title (`i18n.tsx:14-39`).
- `[частично]` Бренд и title ещё не Sqwidix: `document.title` = `Harness Desktop — Workspace`/`Harness Desktop — Рабочая область` (`i18n.tsx:35`), окно Electron — `Harness Desktop — Workspace` (`main/index.ts:20`), wordmark `Harness` (`LeftSidebar.tsx:64`, `StudioShell.tsx:135` `st-rail-label`, `ConversationPane.tsx:26,50`). Цель — `Sqwidix` во всех компонентах с одним i18n-ключом; внутренние пакеты могут остаться `harness`.
- `[частично]` **Обязательно перевести через `t()`:** жёсткие строки `aria-label="Карточка: …"` и `label:"Action"` (`InteractiveReplyCard.tsx:59,67`), `aria-label={\`выбрать ${path}\`}` (`DiffViewer.tsx:33`). Они смешивают языки в EN-сборке (`C-UX-117`) и должны быть обёрнуты в `t()`.
- Весь собственный текст — через `t`; пути, код, ID, имена моделей, пользовательский ввод — verbatim.
- Машинные поля (`severity`, `location`, `evidence`, `status API`) и enum (`read_only|ask|full`) — English; локализованная строка `permissionMode` не является enum и не сравнивается.
- Язык интерфейса не меняет язык содержимого/вывода роли; роль следует языку пользователя, машинные поля English (`SUBAGENTS.md §2`).
- Нет конкатенации переведённых фрагментов; плюрализация — через `Intl.PluralRules`/`chatCount` (существующий `chatCount.ts`).
- Даты/время — `Intl.DateTimeFormat`/`RelativeTimeFormat` (существующий `LeftSidebar.tsx:9-21`).
- Переключение языка не теряет draft/вопрос/этап; новые late-phase строки (Stage/Question/Stop choice/Global Stop) входят в словарь и тест-скан.

### 12.2. Словарь

| EN | RU | Не путать |
|---|---|---|
| Task | Задача | не «тред» в UI |
| Project | Проект | папка |
| Cycle | Цикл | не «сессия» |
| Stage | Этап | не «шаг» |
| Step | Шаг | не «этап» |
| Subagent | Субагент | не «агент» |
| Role | Роль | шаблон |
| Skill | Скилл/навык | не роль |
| Permission | Разрешение | не вопрос |
| Question | Вопрос | `ask_user` |
| Waiting for you | Ждёт вашего ответа | не «пауза» |
| Not checked | Не проверено | не «готово» |
| Stopped | Остановлено | не «завершено» |
| Partial | Частично | не «успех» |

### 12.3. Ключевые строки (проверяемые)

| EN | RU |
|---|---|
| `Stage 2/4 · Drafts survive navigation` | `Этап 2/4 · Черновики переживают переходы` |
| `Waiting for you` | `Ждёт вашего ответа` |
| `Which draft store should I use?` | `Какое хранилище черновиков использовать?` |
| `Allow once` | `Разрешить один раз` |
| `Allow for session` | `Разрешить на сессию` |
| `Allow for project` | `Разрешить для проекта` |
| `Deny` | `Отклонить` |
| `Not checked: …` | `Не проверено: …` |
| `Stop` | `Остановить` |
| `Stopping…` | `Останавливаем…` |
| `Wait for a safe step` | `Дождаться безопасного шага` |
| `Interrupt now` (late only) | `Прервать сейчас` (только поздняя фаза) |
| `Stop all` (late only) | `Остановить все` (только поздняя фаза) |
| `Cycle finished` | `Цикл завершён` |
| `Fake core` | `Демо-ядро` (честно, не «локальный агент») |
| `Local engine` | `Локальный движок` |
| `Not tracked` | `Не отслеживается` |

---

## 13. Клавиатура, фокус, доступность

### 13.1. Глобальные сокращения

| Клавиши | Действие | Статус |
|---|---|---|
| `Ctrl/Cmd+K` | Command Palette | `[есть]` |
| `Ctrl/Cmd+N` | New task | `[есть]` |
| `Ctrl/Cmd+B` | Sidebar | `[есть]` |
| `Ctrl/Cmd+J` | Inspector | `[есть]` |
| `Ctrl/Cmd+,` | Settings (по физическому коду `Comma` в `StudioShell.tsx` для работы на RU-раскладке `Ctrl+б`) | `[новое]`; сейчас `StudioShell.tsx:115` маппит только `/^Key[KNBJ]$/` |
| `Esc` | Закрыть верхний слой (или свернуть карточку вопроса с кнопкой разворачивания); **не** останавливать цикл и **не** отвечать на вопрос | `[частично]` |
| `Enter` | Отправить (composer) | `[есть]` |
| `Shift+Enter` | Перенос строки | `[есть]` |
| `Ctrl+Enter` | Отправить свободный ответ в карточке вопроса; в permission — свой ответ | `[новое]` |
| `1–4` | Перевести фокус на вариант permission (`1` once / `2` session / `3` project / `4` deny) / question (не отправить) | `[частично]` |
| `5` / `D` | Фокус/открытие `Inspect Diff` в permission-карточке | `[новое]` |
| `Tab`/`Shift+Tab` | Фокус внутри карточки/диалога | `[есть]` |
| `ArrowUp/Down/Left/Right` | Список/вкладки/варианты | `[есть]` для вкладок |
| `Home/End` | Первый/последний в списке | `[есть]` для вкладок |
| `Delete` | Закрыть вкладку инспектора | `[есть]` |
| `?` (вне input) | Справка по клавишам (отдельный экран/модальное окно + тест в `cycle-a11y-keyboard.spec.ts`) | `[новое]` |

Правило: `Esc` закрывает drawer/inspector/palette/settings, но **никогда** не останавливает цикл и не отвечает на вопрос. Stop — только явная кнопка.

### 13.2. Фокус

- Permission: фокус на группе/заголовке, не на `Allow`; `1–4` переводят фокус, `5/D` — `Inspect Diff`, `Enter` нажимает выбранную кнопку (клики и клавиши делят единый lock активного `permission_id`); после ответа — следующий логичный элемент/композер (`PermissionCard.tsx:14-17` — существующее правило сохранить).
- Question: фокус на заголовке/`legend`; варианты — radiogroup; `1–4` только переводят фокус (не выбирают и не отправляют), `Space`/стрелки отмечают вариант (`checked`), `Enter` на кнопке отправки или отмеченной опции подтверждает именно текущий `checked`-вариант (не подменяя `default` при `2 + Enter`); `Ctrl+Enter` — свободный текст; `Esc` сворачивает немодальный вопрос в строку с кнопкой разворачивания; после ответа — composer; карточка collapse. `default` не отправляется.
- **Синхронизировано:** `DESIGN.md §8` и `CLIENT-ARCH.md §15.4` приведены к этому канону: фокус на заголовке/группе, `1–4` переводят фокус, `Enter` подтверждает, `Esc` не отвечает и не останавливает. Расхождений больше нет.
- Stage: не перехватывать фокус; обновления — `aria-live=polite`.
- Start: после запуска фокус на статусе цикла, затем композер (`DESIGN.md §8`); не выдёргивать из ввода, если пользователь уже печатает.
- Settings/Palette: native `<dialog>`, focus trap, возврат на opener; существующее.
- Overlay: фон `inert`; после закрытия — opener; drawer — на кнопку.
- Ошибка: фокус на сообщении/поле с ошибкой, `role=alert` для критических.

### 13.3. ARIA/доступность

- Transcript: `role="log"`, `aria-live="polite"`, `aria-relevant=additions` (`[есть]`).
- Stage: `role="status"`/`aria-live=polite`; таймер `role="timer"`, не assertive.
- Question: `<fieldset><legend>`, radio-группа, `aria-describedby` для `why`/ошибки; кнопка Answer с понятным именем.
- Permission: `role=group`, `aria-labelledby/describedby`; kbd-подсказки; не полагаться только на цвет.
- Subagent row: `aria-expanded`, статус текстом, не только цвет/иконка.
- Tabs: `role=tablist/tab/tabpanel`, roving tabindex (`[есть]`).
- Diff: строки — кнопки с `aria-label` (путь/сторона/номер), существующее.
- Контраст: токены `--fg-primary`/`--bg-*`; не ниже AA для текста.
- Motion: `prefers-reduced-motion` отключает анимации; карточки не «прыгают» (`tokens.css`, `app.css`).
- Zoom 200%: без горизонтального скролла страницы; длинные пути переносятся.
- Touch: цель ≥44×44 px на coarse pointer (сейчас 36/34/42 px — C-UX-118); не только hover.
- Скринридер: не читать таймер каждую секунду; `aria-live` только на смену этапа/вопроса.

### 13.4. Тесты доступности

- Keyboard-only сценарий: открыть палитру → задачу → цикл → ответить на вопрос → разрешить → Stop → Settings → закрыть.
- Focus restore после каждого overlay.
- `aria-live` не дублирует; `role=timer` не assertive.
- Нет «ловушки» фокуса в карточке; Tab выходит.
- EN/RU `aria-label` переведены.

---

## 14. Узкий экран

### 14.1. Breakpoints

| Ширина | Поведение |
|---|---|
| ≥ 1024 | 3 колонки; sidebar default 264 (min 220, max 360), inspector default 380 (min 320, max 55% окна) |
| 900–1023 | 3 колонки **только если** inspector влезает (`rightMax ≥ 320`); иначе inspector — overlay. Sidebar не ужимается автоматически: default 264 |
| < 900 | rail сверху; sidebar drawer; inspector overlay; composer sticky (`compactAt=900`) |
| ≤ 660 | Settings CSS compact: уже колонки, скрыты group labels и иконки, nav-tabs 44 px (`settings.css:133-140`) |
| ≤ 540 | Settings rail становится горизонтальным (`matchMedia(max-width:540px)`, `SettingsView.tsx:35`); ориентация стрелок меняется |
| < 540 | карточки одной колонкой; diff только unified; формы Settings не шире экрана |
| < 360 | только footer палитры скрывает первую подпись (`app.css:134`); общего icon-only режима нет — это `[новое]`, не факт |

Существующие пороги: `compactAt = 900` (`StudioShell.tsx:12`), Settings JS `540` (`SettingsView.tsx:35`), Settings CSS `660` (`settings.css:133`), palette footer `360` (`app.css:134`). Chat использует **container queries** от ширины чата, а не viewport: ≤630 скрывает папку/длинный offline-текст, ≤445 скрывает подпись Stop/политики/контекста (`chat.css:161-171`). Поэтому «узкий экран» проверяется и при открытом inspector, который сужает чат.

### 14.2. Схема

```
┌ Sqwidix ──────────────────────────────┐
│ [=] Fix drafts              [Stop]    │
│ Stage 2/4 · 01:12       [Diff] [1.2k] │
├───────────────────────────────────────┤
│ ...                                   │
│ ┌ Stage 2/4 · Drafts survive nav ───┐ │
│ │ Active · step 7 · 01:12   [Hide]  │ │
│ └───────────────────────────────────┘ │
│ [critic-general · Active · Stop]      │
│ ┌ Question · waiting for you ──────┐ │
│ │ ( ) localStorage  ( ) IndexedDB   │ │
│ │ [Other…]                 [Answer] │ │
│ └───────────────────────────────────┘ │
│ [Permission · write]                  │
│ [1 Allow] [2 Session] [3 Project]     │
│ [4 Deny] [Inspect Diff]               │
├───────────────────────────────────────┤
│ [Message…]                            │
│ [+][ask][model v]               [↑]   │
└───────────────────────────────────────┘
```

### 14.3. Правила

- Sidebar drawer: overlay, `inert` фон, `Esc`, focus return; не открывать одновременно с inspector overlay.
- Inspector overlay: `Ctrl+J`/кнопка; закрытие возвращает фокус.
- Карточки: stage — 2 строки; question — варианты stack; permission — 2×2 или stack; subagent — Stop/Ask в строке, перенос при необходимости.
- Diff: split недоступен < 900; unified с горизонтальным скроллом только внутри code; фильтр — сверху.
- Settings: 10 разделов; ≤660 — compact CSS, ≤540 — горизонтальный rail с прокруткой; контент одной колонкой; формы не шире экрана.
- Composer: sticky bottom; при виртуальной клавиатуре поле не уезжает; `textarea` max-height `min(22vh,174px)` сейчас (`chat.css:91`), цель ~40vh — `[новое]`.
- Таблицы Usage/Subagents — карточки на узком; не горизонтальный скролл страницы.
- Палитра: результаты на всю ширину; footer скрывает лишнее < 360.
- Никакого горизонтального скролла `body`; только code/diff внутри контейнера.
- **Touch (факт):** `pointer:coarse` даёт 42 px строкам sidebar, 34 px иконкам, 36 px чат-кнопкам/Stop (`app.css:128-131`, `chat.css:175`); цель 44×44 — `[новое]`, сейчас не выполнена. Stop/Ask/Answer должны иметь доступное имя (текст или `sr-only` + `title`), даже когда ≤445 скрывает видимую подпись Stop; не полагаться только на hover.
- **Stop label:** при container ≤445 подпись `.hc-stop span` скрыта (`chat.css:167`); это допустимо только при сохранённом `aria-label`/`title` и цели ≥44 px; иначе кнопка — дефект.

---

## 15. Существующее vs новое

### 15.1. Аудит компонентов

| Компонент | Что есть (факт) | Целевое | Метка |
|---|---|---|---|
| `StudioShell.tsx` | 3 области, ресайз, rail, compact <900, overlays, inert, focus restore, shortcuts `StudioShell.tsx:12,20-46,48-75,77-157`; inspector overlay уже при 900–1023, если `rightMax<320` | добавить cycle badge/status, вопросы/этапы в canvas, не ломать overlay | `[частично]` |
| `LeftSidebar.tsx` | wordmark `Harness`, back/forward, New thread, Nodes, Palette, folders, thread search, pinned/recent, Stop через `requestStopThread`→`PermissionCard` `LeftSidebar.tsx:57-102` | Tasks/Projects/Pinned/Search, статусы, `?`/`↻` badges, pinned projects, один graceful Stop без permission-карточки | `[частично]` |
| `ConversationPane.tsx` | header, transcript, user/thought/tool/card/assistant, working, change summary, jump, progress pills, approval slot, composer `ConversationPane.tsx:21-167` | stage/question/permission/subagent/summary cards, cycle header | `[частично]` |
| `Composer.tsx` | 20k limit, Enter/Shift+Enter, IME, `+` menu, policy pill `t("Local","Локально")`, context count, local model, **мгновенный demo Stop** `Composer.tsx:9-74` | model selector, permission selector `read_only\|ask\|full`, Cycle/Subagent menu, real graceful steer/stop, один Stop | `[частично]` |
| `RightTabbedPane.tsx` | Diff/Swarm/Plan/Nodes/agent tabs, roving, close, overlay `RightTabbedPane.tsx:152-189` | Diff/Stages/Subagents/Usage/Nodes; real data | `[частично]` |
| `SettingsView.tsx` | dialog, groups, 10 pages **другой IA**, roving, Esc, focus trap, <540 horizontal, CSS compact ≤660 `SettingsView.tsx:22-33,55-152` | ровно 10 обязательных разделов incl Data; deep-link; keep shell | `[частично]` |
| `CommandPalette.tsx` | dialog, search actions/folders/threads, groups, IME, keyboard `CommandPalette.tsx:29-107`; нет Cycle/Stop/Ask/Diff/Rewind/Export/Settings→section; legacy `quality` («work for 3 hours») перехватывает поиск; закрывается до `entry.run()` и `!entry.id === "settings"` ломает возврат фокуса | единая палитра с EN/RU алиасами цикла, отключением `quality` в режиме цикла, показом RPC-ошибок внутри палитры, `settings.<section>` в поиске/нижней группе и `!entry.id.startsWith("settings")` | `[частично]` |
| `PermissionCard.tsx` | Allow/Inspect/Deny/alternative, 1–4 (1 Allow,2 Inspect,3 Deny,4 alternative), safe focus group, используется и для owner-действий `PermissionCard.tsx:8-53` | scopes once/session/project, critical rules, audit; отдельный `ConfirmDialog` для owner-действий | `[частично]` |
| `StudioDiffViewer.tsx` | unified/split, filter, paging, select, apply/rollback, comments `StudioDiffViewer.tsx:9-290` (`@@` неинтерактивны, `autoFocus`, сброс черновика при ошибке) | cycle snapshot, hashes, Rewind Timeline (`base`/`current` в `1..5`, `per-write` в `6 late`), 3-way `Safe/Unsafe/Ignored`, интерактивные `@@` для Steer/черновика (`redact()` + `safeRelPath`, `Esc` только на форме) | `[частично]` |
| `AppearanceSection.tsx` | language, themes, fonts, preview | keep; add density/motion optional | `[есть]` |
| `ModelsPolicySection.tsx` | local model, permission display, plan/approvals notes | providers, routing, reviewer, execution policy | `[частично]` |
| `UsageBudgetSection.tsx` | counts by conversation/folder; «costs not tracked» | сохранить реальные локальные счётчики диалогов + добавить cycle tokens/cost/cache hit rate (`Fake ·` в 0.5, карточки `<540px`) | `[частично]` |
| `i18n.tsx` | en/ru, t, localStorage, document.lang | keep; extend glossary/plural | `[есть]` |
| `tokens.css` | themes, radii, colors, diff colors, focus | keep; new status tokens if needed | `[есть]` |

### 15.2. Новые компоненты (предлагаемые имена)

Это **не** существующий код; имена — для планирования, не для импорта.

| Компонент | Ответственность | Зависимости |
|---|---|---|
| `CycleLauncherCard` | цель, срок, скилл, доступ, снимок, Start/Cancel | `[протокол]` cycle.start |
| `CycleStatusBar` | `↻ Stage N/M · step · timer`, Stop, What is it doing? | stage/step/status |
| `StageCard` | активный/итоговый этап, collapse, diff, not_checked | stage events |
| `StageSummary` | итог этапа, роли, evidence | stage.finished |
| `QuestionCard` | `ask_user`, options, default, why, free text, Answer | question/answer |
| `QuestionQueue` | FIFO, `1 of N`, collapsed answered | pending_questions |
| `ConfirmDialog` | нейтральное подтверждение действий владельца (unlink, save profile, stop example), не permission агента | local UI |
| `StopChoiceDialog` | graceful vs interrupt; только поздняя фаза и capability `interrupt`; default graceful | stop capabilities |
| `GlobalStopList` | `↻ N`, список циклов из любой папки, `Стоп всех`; поздняя фаза | cycle.status/stopAll |
| `SubagentRow` | Active/Completed/Stop/Ask, turns, model, findings | child.* |
| `SubagentResultCard` | findings/verdict, checked/not_checked | child.result/finish |
| `CycleSummaryCard` | итог цикла, stop reason, partial, export | finished/stopped |
| `PermissionScopes` | once/session/project/deny, critical rules | approval scope |
| `UsageMeter` | tokens/cost/cached, estimated, budget | usage events |
| `EngineBadge` | Fake core/Local engine/Offline/Error | app.info/status |
| `RecoveryBanner` | resume/checkpoint/diff after crash | checkpoint |
| `Settings/GeneralPage` | engine/workspace/snapshots/approvals/resources/diagnostics | reuse sections |
| `Settings/ModelPage` | providers/default/reviewer/routing | model catalog |
| `Settings/SubagentsPage` | list/editor | roles/local |
| `Settings/SkillsPage` | list/detail/enable | skills index |
| `Settings/CommandsPage` | list/editor | commands |
| `Settings/HooksPage` | list/editor/trust | hooks |
| `Settings/McpPage` | servers/tools/status | MCP |
| `Settings/DataPage` | sessions/snapshots/checkpoints/logs/audit | storage |

### 15.3. Что нельзя делать при переиспользовании

- Не выдавать `Fake core`/демо-агентов (`Design`, `Review`, `Studio`) за реальные субагенты; текущий `RightTabbedPane` — снимок демо-треда.
- Не выдавать локализованную заглушку `Local`/«Локально» за `read_only|ask|full` или за enum; `Local`/`Локально` — заглушка.
- Не переносить два текущих Stop (мгновенный composer и sidebar-подтверждение через `PermissionCard`) в цикл; целевой Stop один и graceful.
- Не использовать `PermissionCard` для действий владельца (unlink/save profile/stop example); для них — `ConfirmDialog`.
- Не выдавать `Model` `Local review`/`Local notes` за провайдерские модели.
- Не выдавать `UsageBudgetSection` за учёт токенов/стоимости.
- Не выдавать существующий Diff за снимок цикла: сейчас это example/patch/preview/staging.
- Не выдавать `task.run` (SSH/detach) за локальный цикл; для v0.0.2 нужен `cycle.*`/sidecar.
- Не считать наличие `roles/*.md` за подключённый реестр.
- Не добавлять `never` в UI.
- Не писать «секреты не читаются»; гарантируется только отсутствие логирования/экспорта без разрешения + redaction.

---

## 16. Список экранов и состояний (чек-лист)

| # | Экран/состояние | Обязательные варианты |
|---|---|---|
| 1 | Workspace wide | no project, project, task, cycle, waiting, error |
| 2 | Workspace narrow | drawer closed/open, inspector overlay, waiting |
| 3 | Sidebar | pinned, tasks by status, projects, search, empty, loading, error |
| 4 | Search | empty query, results, no results, loading, error |
| 5 | Empty task | greeting, CTA, fake badge |
| 6 | Chat normal | user/assistant/tool/thought/card, history scroll, jump |
| 7 | Cycle launch | empty, suggestion, error, warning (big folder/secrets), Start disabled |
| 8 | Cycle active | starting, running, waiting_user, waiting_permission, waiting_children, stopping (graceful; interrupt только late), recovered, crashed |
| 9 | Stage active | N/M или N при total:null, step, timer, roles, collapse, Stop |
| 10 | Stage result | wire done→passed, failed/skipped/partial/aborted, evidence, not_checked, diff |
| 11 | Question | root-only; 1 option/2–4 options/free text, default, FIFO, answered, cancelled, expired/error |
| 12 | Permission | allow_once/session/project/deny, critical, inspect diff, alternative, expired, denied; owner actions — ConfirmDialog |
| 13 | Subagent | queued/running/waiting/stopping/completed/failed/stopped, foreground/background, per-child stop unsupported |
| 14 | Subagent result | findings, verdict, checked/not_checked, no findings |
| 15 | Cycle summary | completed/stopped/deadline/error/recovered/partial/closed_timeout/interrupt/child_crash |
| 16 | Diff | none/example/patch/preview/staging/cycle, unified/split, conflict, applied/rolled back |
| 17 | Inspector | Diff/Stages/Subagents/Usage/Nodes, empty/loading/error |
| 18 | Palette | actions/projects/tasks, no results, IME |
| 19 | Settings shell | wide/narrow, loading, dirty, save/cancel/error |
| 20 | General | engine, workspace, snapshots, approvals, resources, diagnostics |
| 21 | Appearance | language, theme, fonts, preview |
| 22 | Model | provider configured/missing, default/reviewer/inherit, routing |
| 23 | Subagents settings | list/empty/editor/invalid/save/delete |
| 24 | Skills settings | list/empty/detail/disabled/invalid |
| 25 | Commands settings | list/empty/editor/invalid |
| 26 | Hooks settings | list/empty/editor/trust/blocked |
| 27 | MCP settings | list/empty/connected/error/disabled/tools |
| 28 | Usage | no data/partial/estimated/budget |
| 29 | Data | sessions/snapshots/checkpoints/logs/audit/retention/reset |
| 30 | Slow | 300ms/8s/30s/60s no events/retry 1-3; Stop graceful доступен |
| 31 | Errors | engine/provider/bridge/folder/snapshot/conflict/permission/subagent/hook/MCP/export/close-timeout |
| 32 | Recovery | graceful close (checkpoint ≤8s), close timeout, sidecar crash, host crash, explicit resume, diff after checkpoint |
| 33 | Notifications | question, permission, finish, error, queue |
| 34 | EN/RU | all above in both languages |
| 35 | Keyboard/focus | all overlays, cards, tabs, palette, settings; question/permission heading focus; digits move focus, Enter confirms |
| 36 | Narrow ≤660/≤540/<360 + container ≤630/≤445 | cards, settings rail, diff, palette, composer, Stop label/44 px |
| 37 | Stop | one semantic: graceful now; interrupt late+capability; global Stop late; no permission-card Stop |
| 38 | Settings IA | 10 canonical pages incl Data; current 10 mapped; deep-link; Ctrl+, |

---

## 17. Acceptance criteria

Критерии считаются выполненными только с тестом/доказательством. `Fake core` допустим для UI-тестов; реальный движок — отдельный gate.

### A. Scope и честность

- **C-UX-001.** `CLIENT-UX.md` существует, описывает v0.0.2, не меняет код; ссылки на существующие компоненты корректны на дату среза.
- **C-UX-002.** `ask_user`, `question`, `waiting_user`, `answer`, `stage`, `stage.started`, `stage.finished`, `stage_id`, `stop(interrupt)`, `aborted`/`effect`, глобальный Stop явно входят в v0.0.2 по фазам §1.2: fake-core UI — 0.5, реальный engine — поздняя фаза 6; ни в UI, ни в тестах нет флага «v2»/«deferred» для них.
- **C-UX-003.** UI не выдумывает этапы/вопросы: без `stage.*` — `Шаг N` + плашка «Движок не передал этапы»; без `question` — нет карточки и `Asked N`; с событиями — только фактические N/M и `question_id`.
- **C-UX-004.** Fake-core явно помечен постоянным бейджем `Fake core` / `Демо-ядро` (всегда, когда реальный движок не подключён, а не только в dev); ни один экран не утверждает, что запущен реальный провайдер/агент.
- **C-UX-005.** Документ не утверждает, что `cycle.*`, atomic write, modes, roles, MCP, `interrupt`, global Stop уже работают; все такие места помечены `[протокол]`/`[новое]`/`[частично]`.
- **C-UX-006.** Секреты не отображаются, не логируются, не экспортируются; поля ключей write-only/маска.

### B. Workspace/sidebar

- **C-UX-010.** Sidebar содержит `New task`, поиск, `Pinned`, `Tasks` (Active/Waiting/Completed/Stopped/Failed), `Projects`, footer; пустые состояния для каждого.
- **C-UX-011.** Статусы задач соответствуют событиям: Active `↻`, Waiting `?`, Completed `✓`, Failed/Stopped `×/■`; нет статуса без источника.
- **C-UX-012.** Pinned задачи и проекта сохраняются между перезапусками; unpin возвращает в обычную группу.
- **C-UX-013.** Поиск ищет title/project/message snippet; no results/empty/loading/error; не отправляет данные в сеть.
- **C-UX-014.** Проект можно открыть/отвязать; отвязка не удаляет файлы и требует подтверждения.
- **C-UX-015.** Переключение задачи/проекта не останавливает цикл; локальный Stop остаётся доступным. Глобальный `↻ 1` и `Стоп всех` — поздняя фаза (C-UX-112), в раннем срезе не имитируются.
- **C-UX-016.** Sidebar работает с клавиатуры; `aria-current`/`aria-pressed`; drawer закрывается `Esc` с возвратом фокуса.
- **C-UX-017.** Длинные названия не ломают ряд; tooltip/aria-label; Stop доступен по фокусу.
- **C-UX-018.** На <900 sidebar — overlay, фон inert, без горизонтального скролла.

### C. Chat, stage, summary

- **C-UX-020.** Чат показывает stage-карточку `Stage N/M · title` из `stage.started`; N/M не вычисляется UI.
- **C-UX-021.** Шаги группируются по `stage_id`; без `stage_id` — вне этапа/fallback, без выдуманной группы.
- **C-UX-022.** Активный этап показывает step, timer, roles, Stop, What is it doing?; обновления `aria-live=polite`.
- **C-UX-023.** `stage.finished` с wire `done` даёт UI-label `passed`; `failed/partial/aborted/skipped` не выдаются за passed; evidence, not_checked, files; «не проверено» видно всегда.
- **C-UX-024.** Итог цикла показывает stop reason из набора `user|deadline|budget_exceeded|seconds_exhausted|model_error|protocol_errors|child_crash|crash|window_close|interrupt|disconnect|shutdown`, stages/steps, files, not_checked, partial; не выдаёт stopped/error/crashed/closed_timeout за completed.
- **C-UX-025.** `Show diff` открывает Diff с файлами этапа; `Open Markdown`/`Copy` работают; экспорт не содержит секретов.
- **C-UX-026.** Карточки не модальные; Stop доступен; автоскролл не выдёргивает из истории; есть Jump to latest.
- **C-UX-027.** Stage card collapse/expand сохраняется в задаче; клавиатура/aria-expanded.
- **C-UX-028.** При отсутствии `stage.*` — fallback `Шаг N` + честная плашка; E2E подтверждает отсутствие вымышленных N/M.
- **C-UX-029.** Summary не показывает «success», если `partial=true`/`status=failed`/`not_checked` не пуст.
- **C-UX-030.** Review-кнопки `Принять/Вернуть` показываются только при поддержке протокола; иначе скрыты.

### D. `ask_user`

- **C-UX-031.** `question` создаёт карточку с `question_id` и текстом; options — либо нет/пусто, либо 2–4 объекта `{id,label,description?}`; default (id, предвыбран, не отправлен), если задан; why, step, stage_id, branch, source=`root`.
- **C-UX-032.** Ответ отправляет `answer` ровно с одним из `option_id` или `text`; повторный ответ disabled; карточка collapse «Answered: …»; `default` никогда не отправляется сам.
- **C-UX-033.** Ответ идемпотентен: тот же ответ — ack; другой — `question_already_answered`; после stop — `question_cancelled`; после terminal — `cycle_terminal`; ошибка не теряет карточку.
- **C-UX-034.** `waiting_user` показывает «Ждёт вашего ответа»; уже запущенные дети/инструменты могут продолжаться, новые независимые проверки не стартуют и модель не вызывается; UI не выдумывает «independent checks», если нет `child.*`.
- **C-UX-035.** Несколько вопросов: FIFO, один активный, `+N more waiting`, `Asked N` (root-вопросы); ответ на первый открывает следующий.
- **C-UX-036.** Критик/клиент/ревьюер с `can_ask_user=false` не создаёт вопрос; child-вопросы не появляются в v0.0.2; UI не показывает Ask/Asked у субагентов.
- **C-UX-037.** `Stop` отменяет вопрос (`by:"stop"`/cancelled, `partial:true`); ответ после stop/terminal возвращает `question_cancelled`/`cycle_terminal` и не меняет цикл; после reopen pending вопрос восстанавливается из `questions.jsonl`.
- **C-UX-038.** Вопрос не блокирует чтение истории, Diff, Settings, Stop; не модальный; фокус на заголовке/`legend`, не на первом варианте; `1–4` фокусируют, `Space`/стрелки выбирают (`checked`), `Enter` подтверждает только `checked`, `Esc` сворачивает в строку с кнопкой разворачивания и не отвечает.
- **C-UX-039.** `jev_ask`/permission никогда не отображаются как `question`; типы карточек различимы текстом и иконкой.
- **C-UX-040.** Вопрос не обходит права: опасное действие всё равно проходит permission; ответ не является разрешением.

### E. Субагенты

- **C-UX-041.** Строка субагента (`0.5 fake | 1..5 core` фазы 2.5–4) показывает `role`, `status`, `elapsed`, `turns/max_turns`, фактическую `model` (из `child.started.model`, `inherit` резолвится), `read-only`/`Foreground|Background`, `findings`, `last activity`; `asked` не рисуется (root-only). На `< 540 px`/`≤ 445 px` чипы складываются в 2 строки с touch-целью `≥ 44 px`; `failed` авто-раскрывает строку без кражи фокуса.
- **C-UX-042.** `Active N`/`Completed N` (`Running / Ended`) считаются по событиям; `failed`/`stopped` имеют отдельные бейджи и не попадают в `Completed N`. Запросы прав субагента маршрутизируются в родительский чат с указанием инициатора (`child_id`/роль).
- **C-UX-043.** `Stop` — graceful; `Stopping…` до фактического `child.finished`/`stopped`; нет «interrupt now»; per-child stop (`target:"child"`) — `6 late` (`per_child_stop`), в раннем срезе кнопка `disabled` с причиной «Per-child stop не поддержан», без скрытого стопа всего цикла.
- **C-UX-044.** `Ask` у субагента disabled с причиной «Questions are root-only»; `Asked N` у субагента не рисуется; root-вопрос открывается из задачи/цикла.
- **C-UX-045.** Результат: verdict/findings/checked/not_checked; нет findings — честно «0 findings», не выдуманный успех; typed `findings` — `6 late`.
- **C-UX-046.** Субагенты независимы: результаты не видны siblings до завершения этапа; UI не подмешивает.
- **C-UX-047.** Нет вложенности; foreground/background видимы; `maxTurns 4` — дефолт, не потолок.
- **C-UX-048.** Демо-«агенты» (`Design`, `Review`, `Studio`) не выдаются за реальные; в цикле не отображаются. Завершённые read-only шаги (`read`, `search_files`/`grep`, `list_dir`) сворачиваются по `Turn Process Folding` (`GroupTree`, ключ `(agent, stage_id ?? "main", first_seq)`) с сохранением раскрытия при `replay + live` и пагинации (`NOT RUN`: `cycle-tool-folding.test.tsx`, `cycle-subagents.test.tsx`, `findings-card.test.tsx`).

### F. Composer, model, permissions

- **C-UX-050.** Composer содержит textarea, `+`, permission selector wire `read_only|ask|full` (UI-label `read-only`), model selector, Send/Steer/Stop.
- **C-UX-051.** `+` содержит Cycle и Subagent (new) + существующие пункты; клавиатура/`Esc`/focus return; disabled с причиной.
- **C-UX-052.** Model selector показывает только доступные модели; unavailable disabled с причиной; `inherit` только для субагентов; Manage → Settings → Model.
- **C-UX-053.** Permission selector по умолчанию `ask`; `full` требует подтверждения; `never` отсутствует; disabled при отсутствии движка, `Not connected` вместо `Local`; локализованная строка не отправляется как режим.
- **C-UX-054.** Смена режима не обходит hard floor; `read_only` не пишет; `ask` спрашивает; `full` не отключает danger/secret/network; unknown fail-closed.
- **C-UX-055.** Send/Steer/Stop: running → Steer + Stop; ранний Stop — graceful, `Stopping…`, очередь сообщений видна, повторный Stop disabled; interrupt — только C-UX-111.
- **C-UX-056.** 20k limit, Enter/Shift+Enter, IME, draft per task, ошибка `aria-invalid`; пустой ввод disabled.
- **C-UX-057.** Нет ключа/модели/движка — Send disabled/карточка, без фейкового ответа.
- **C-UX-058.** На узком экране selector'ы доступны, не обрезаны; touch-target 44 px — цель (сейчас 36/34/42 px).

### G. Settings

- **C-UX-060.** Settings содержит ровно обязательные 10 разделов: General, Appearance, Model, Subagents, Skills, Commands, Hooks, MCP, Usage, Data; каждый открывается напрямую; Data не теряется.
- **C-UX-061.** General: engine status, workspace/SSH, snapshots/exclusions, approvals/network, resources, diagnostics, notifications; существующие Workspaces/Resources/Doctor переиспользованы, а не выброшены.
- **C-UX-062.** Appearance: EN/RU, 5 тем, шрифты 12–18, preview; язык сохраняется; контент не переводится.
- **C-UX-063.** Model: providers configured/missing, default/reviewer/inherit, routing, unavailable reason; ключи не видны.
- **C-UX-064.** Subagents: list/editor со всеми полями; read-only/can_ask_user/background/max turns; Save/Cancel/Delete; валидация; unsaved guard.
- **C-UX-065.** Skills: list/detail/enable/disable/source/sha256; invalid/empty/error; no marketplace.
- **C-UX-066.** Commands: list/editor/source/enabled; slash-команды; no arbitrary shell; ошибка без фейкового успеха.
- **C-UX-067.** Hooks: 10–12 событий, matcher, timeout, onError, trust sha256, enabled; hook не отменяет deny/ask.
- **C-UX-068.** MCP: servers/transport/status/tools/permissions; add/test/retry; secrets write-only; `Not connected` честно.
- **C-UX-069.** Usage: counts + tokens/cost/budget; `Not tracked`/`estimated`; no invented cost.
- **C-UX-070.** Data: sessions/snapshots/checkpoints/logs/audit/retention/reset; export без секретов; удаление с подтверждением.
- **C-UX-071.** Settings wide/narrow: CSS compact ≤660, horizontal rail ≤540; focus trap; Esc; возврат фокуса; dirty guard; loading/error/empty.
- **C-UX-072.** Ни одна страница не сохраняет «успех», если IPC/движок вернул ошибку; `Local`/`Not connected` не выдаются за рабочий mode.

### H. Diff, usage, states

- **C-UX-080.** Diff (`0.5 fake | 4 real UI`) показывает snapshot/base/result, статус, unified/split, filter, paging, binary («binary — недоступно»)/rename/conflict; при `diffOrigin === "cycle"` кнопка `Apply selected` отсутствует. Интерактивный клик по строке или `@@` открывает inline-форму «Исправь этот кусок» (`rel_path:L<start>-L<end>` + redacted-цитата ≤ 500 симв. через `redact()` + `safeRelPath`, без `secret_paths`/`.env`/`.git`) с действиями «В черновик» (квота и счётчик) и «Отправить Steer» (строго при `running`, очистка черновика только после `ok:true`, `Queued for the next safe step` → `steer.applied`); `stale hunk` при смене `result_hash`; `Esc` закрывает только форму и возвращает фокус на кнопку строки (`NOT RUN`: `cycle-diff-hunk-comments.test.tsx`, `e2e/cycle-diff-steer.spec.ts`).
- **C-UX-081.** Rewind Timeline (`0.5 fake | 1..5 core (base vs current) | 6 late (per-write/stage)`): предпросмотр `cycle.rollbackPreview` раскладывает файлы в 3-way `Safe / Unsafe / Ignored`; `Rollback` (`cycle.rollback`) строго `disabled` при активном/ожидающем цикле, в `read_only` и при неразрешённых `Unsafe` (свежая правка не затирается); подтверждается через `ConfirmDialog` с возвратом фокуса; вертикальный stack `< 540 px` с `aria-current="step"` (`NOT RUN`: `cycle-rewind-timeline.test.tsx`, `bridge.test.ts::cycle_diff_and_rollback_guard`, `test_cycle_rollback_conflicts.py`).
- **C-UX-082.** Rollback только при совпадении hash; созданные/удалённые файлы — по hash; иначе conflict; path traversal/symlink в `resolutions` отвергается (`forbidden`); после `crashed` последняя durable-точка помечается `partial`.
- **C-UX-083.** Snapshot unavailable → Only diff/Cancel; нет записи; exclusions видны; partial rollback предупреждён.
- **C-UX-084.** Usage (`0.5 fake | 1..5 core` фазы 3–5; `[P0 OPEN]` на wire `PROTOCOL.md`): честно различает `provider | estimated | Not tracked`; Cache hit rate = `cached / (input + cached)` (`n/a` вместо `0%` при отсутствии данных); разбивка по фактическим моделям (`inherit` резолвится), ролям (`reviewer` под `D11`) и этапам (при `stage`); в `0.5 fake` — префикс `Fake ·` без затирания реальных локальных счётчиков `Settings → Usage`; `< 540 px` — карточки; `80%` `budget.warning` и `Not tracked` fallback/подтверждение (`NOT RUN`: `cycle-usage-panel.test.tsx`, `cycle-budget-warning.test.tsx`, `test_cycle_budget_fuse.py`).
- **C-UX-085.** Empty/loading/error/slow состояния есть на каждом экране; skeleton, Retry, Stop, no fake progress.
- **C-UX-086.** Slow thresholds 300ms/8s/30s/60s; provider retry 1/3–3/3; Stop доступен.
- **C-UX-087.** Close/crash: graceful close → stopAll + checkpoint + kill `-pgid` ≤5 с (`5000 мс`); close timeout → state `crashed`, wire reason `window_close` (`closing_timeout` — UI-ярлык), не «пауза»; sidecar crash → banner + explicit Resume; host crash → EOF checkpoint/recovering; diff после checkpoint.
- **C-UX-088.** Notifications: вопрос/разрешение/завершение/ошибка; очередь; no spam; системные не обещаны.

### I. EN/RU, keyboard, a11y, narrow

- **C-UX-090.** Все собственные строки переведены EN/RU; пути/код/ID/модели — verbatim; машинные поля English; enum `read_only|ask|full` не переводится.
- **C-UX-091.** Переключение языка не теряет draft/вопрос/этап; `document.lang` и title обновляются; title/wordmark бренда — Sqwidix, не захардкоженный Harness.
- **C-UX-092.** All shortcuts из §13.1 работают; `Ctrl+,` (`e.code === "Comma"`) открывает Settings; единая `CommandPalette` (`Ctrl+K`) включает EN/RU команды цикла («Вруби цикл…», «Стоп», «Глобальный стоп» `6 late`, «Открыть Diff», «Rewind», redacted «Экспорт отчёта» до `D4`, 10 `Settings → <section>` в поиске/нижней группе), отключает legacy `quality` в режиме цикла, показывает RPC-ошибки внутри палитры, защищена от IME `Enter`, корректно возвращает фокус (`!entry.id.startsWith("settings")`) и не раздувает топ на `< 360 px`; `Esc` не останавливает цикл и не отвечает; `?` help (`NOT RUN`: `command-palette-cycle.test.tsx`, `studio-settings.test.tsx`, `e2e/cycle-a11y-keyboard.spec.ts`, `e2e/cycle-narrow.spec.ts`, `e2e/cycle-en-ru.spec.ts`).
- **C-UX-093.** Focus: permission не на Allow; question на заголовке/legend; `1–4` фокусируют, Enter подтверждает; settings/palette/drawer возвращают opener; фон inert.
- **C-UX-094.** ARIA: log/live/timer/radiogroup/group/tablist; статус не только цветом; contrast AA.
- **C-UX-095.** Reduced motion; zoom 200%; touch targets 44 px (текущие 36/34/42 — дефект); screen reader сценарий проходит.
- **C-UX-096.** Narrow: 900 compact, 660 Settings CSS, 540 Settings rail, 360 palette footer; chat container ≤630/≤445; no body horizontal scroll; cards stack; diff unified; Stop label/44 px.
- **C-UX-097.** Composer sticky, не уезжает при виртуальной клавиатуре; Stop/Ask/Answer видимы и имеют доступное имя.

### J. Тесты и доказательства

- **C-UX-100.** jsdom: все карточки/состояния/фокус/EN-RU; fake-core; no network.
- **C-UX-101.** Chromium E2E: start gate, stage N/M, root question/answer, subagent Stop (Ask disabled root-only), permission scopes, diff conflict, graceful Stop, recovery; отдельные late-сценарии interrupt/global stop — на fake-core.
- **C-UX-102.** E2E `stage-question-present` заменяет старый `fake-no-stage-question`; тест падает, если карточки скрыты.
- **C-UX-103.** E2E `no-fake-stage`: при отсутствии stage-событий нет вымышленных N/M; есть fallback.
- **C-UX-104.** E2E `permission-no-never`: в DOM/селекторе нет `never`; full не обходит danger/secret.
- **C-UX-105.** Manual: Electron close/resume, close timeout, crash, narrow window, screen reader smoke; WebKitGTK — если доступен.
- **C-UX-106.** Никаких реальных ключей/сетевых вызовов в тестах; fake-core не пишет в проект.
- **C-UX-107.** Каждый acceptance ID имеет ссылку на тест/файл доказательства в отчёте; новые тесты Волны 10 (`cycle-diff-hunk-comments.test.tsx`, `e2e/cycle-diff-steer.spec.ts`, `cycle-rewind-timeline.test.tsx`, `bridge.test.ts::cycle_diff_and_rollback_guard`, `test_cycle_rollback_conflicts.py`, `cycle-tool-folding.test.tsx`, `cycle-subagents.test.tsx`, `findings-card.test.tsx`, `command-palette-cycle.test.tsx`, `studio-settings.test.tsx`, `e2e/cycle-a11y-keyboard.spec.ts`, `e2e/cycle-narrow.spec.ts`, `cycle-usage-panel.test.tsx`, `cycle-budget-warning.test.tsx`, `test_cycle_budget_fuse.py`, `e2e/cycle-en-ru.spec.ts`) имеют статус `NOT RUN` и должны быть внесены в `PLAN.md §Test manifest` и `IMPLEMENTATION-BACKLOG.md §13` (`[P1 OPEN]`).

### K. Поздняя фаза v0.0.2 и сквозные инварианты (добавлено редакцией 2)

- **C-UX-108.** Явная матрица §1.2 соблюдена: `ask_user`/`question`/`waiting_user`/`answer` и `stage`/`stage.started`/`stage.finished`/`stage_id` — fake-core UI в 0.5, реальный engine в фазе 6; `interrupt`/`aborted`/`effect` и глобальный Stop — фаза 6; ни один пункт не помечен «v2»/«deferred» в UI или тестах. Fake-core покрывает все четыре сценария, реальный sidecar без них честно показывает fallback.
- **C-UX-109.** `ready.capabilities` (`ask_user|stage|interrupt|permission|follow`) и host capability `stop_all` (`app.info`/`cycle.status`) — единственный источник видимости поздних элементов: отсутствие capability скрывает элемент или блокирует его с причиной, но не имитирует событие и не рисует карточку.
- **C-UX-110.** Один Stop: composer, header, sidebar и global Stop вызывают один `cycle.stop`; Stop не открывает `PermissionCard`, не спрашивает «Allow/Deny» и не различается по поведению между composer и sidebar. Текущие два demo-поведения (`Composer.tsx:67`; `requestStopThread` в `studio.tsx:112-115`) не переносятся. `Stopping…`, повторный Stop disabled, terminal `stopped partial:true`.
- **C-UX-111.** Interrupt (поздняя фаза): только при capability `interrupt`; диалог default = graceful, `Esc` не останавливает; interrupt — best effort с `aborted`/`effect`/`stop.deferred` (который отменяет короткий `2000 мс` таймер и переходит на graceful); hard kill — `crashed`; UI никогда не пишет «мгновенно остановлено». В раннем срезе опция/диалог отсутствуют.
- **C-UX-112.** Global Stop (поздняя фаза): `↻ N` и список циклов видны из любой папки только при host capability `stop_all`; `Стоп всех` требует подтверждения; terminal на каждый цикл; ранний срез — локальный Stop, без выдуманного global badge.
- **C-UX-113.** Per-child stop: `cycle.stop {target:"child"}` — поздняя/`unsupported`; кнопка `Stop` ребёнка disabled с причиной, если протокол не поддерживает; весь цикл не останавливается скрыто.
- **C-UX-114.** Close/crash: close = `stopAll(graceful)` + checkpoint + kill `-pgid` ≤5 с (`5000 мс`); timeout → state `crashed` с wire reason `window_close` (`closing_timeout` — UI-ярлык), не «пауза»; sidecar/host crash → recovery banner, diff, explicit Resume; `completed` невозможен без `finished {partial:false, stop_reason:"finish"}`.
- **C-UX-115.** Permission enum: wire `read_only|ask|full`, UI-label `read-only`; default `ask`; `never` отсутствует; `Local`/`Локально` — не enum и не отправляется; Settings/Usage/composer показывают одно машинное значение; unknown fail-closed.
- **C-UX-116.** Settings: ровно 10 обязательных разделов incl Data; текущие 10 страниц отображены/перенесены, не потеряны; deep-link `settings.<section>`; `Ctrl+,`; default General; CSS ≤660 / rail ≤540.
- **C-UX-117.** EN/RU и бренд: весь собственный текст через `t`; enum и машинные поля English; window title и `document.title` из одного i18n-ключа; wordmark `Sqwidix` (внутренние пакеты могут остаться `harness`); legacy `Карточка:`/`выбрать …`/`Action` не протекают в EN-сборку.
- **C-UX-118.** Narrow/touch: проверены 900/660/540/360 и container 630/445; 44×44 для Stop/Ask/Answer/header; Stop сохраняет доступное имя при скрытой подписи; composer sticky; нет горизонтального скролла body; Settings rail не ломается.

### Definition of Done (клиентская часть v0.0.2)

1. Все S-01…S-33 достижимы на fake-core; новые состояния Stop/interrupt/global Stop/close-timeout — тоже.
2. `ask_user` и `stage` работают end-to-end на fake-core и имеют протокол для реального sidecar; в реальном engine это поздняя фаза 6, не ранний срез и не v2.
3. `interrupt` и глобальный Stop имеют fake-сценарий 0.5 и capability-gated позднюю фазу 6; ранний срез честно ограничен graceful/local Stop.
4. Существующие компоненты переиспользованы; новые — отдельные, не ломают старую студию.
5. Все acceptance ID закрыты или явно `blocked` с причиной; `deferred` для `ask_user`/`stage`/`interrupt`/global Stop запрещён — допускается только фаза 6 с `NOT RUN`.
6. EN/RU, клавиатура, фокус, узкий экран проверены.
7. Нет фейковых утверждений о работающем движке/моделях/стоимости.

---

## 18. Ручной acceptance-сценарий

1. Открыть workspace без проекта → видно empty state и «Выбрать папку»; выбрать папку.
2. `Ctrl+N` → новая задача; ввести цель; открыть `+ → Cycle…`.
3. Карточка запуска: цель, срок, скилл `Авто`, доступ `ask`, снимок; `Start` disabled без цели; `Esc` закрывает, не запуская.
4. `Start` → статус `Stage 1/4`, шаг 1; без `Start` ничего не произошло.
5. Дождаться `Stage 2/4`; свернуть/развернуть карточку; `What is it doing?`; `Stop` доступен.
6. Появляется root-вопрос `ask_user`: фокус на заголовке; `1–4` фокусируют, `Enter` подтверждает; отправить; карточка collapse; `Asked 1`; уже запущенный независимый субагент продолжает, новые проверки не стартуют.
7. Появляется разрешение на запись: `Allow once`; карточка collapse; Diff открывается.
8. Субагент `Active`; нажать `Stop` → `Stopping…` → `Stopped`; результат partial; `Ask` disabled «root-only».
9. `Stage 2/4` finished: wire `done` показан как passed, evidence, not_checked; `Show diff` открывает файлы.
10. `Stage 3/4` с конфликтом: 3-way, применить нельзя без выбора; откат не затирает свежую правку.
11. `Stop` цикла (composer или sidebar — одно поведение) → `Stopping…` → итог `Stopped by user`, checkpoint; `Continue` только если resume доступен; «прервать сейчас» отсутствует в раннем срезе.
12. Открыть `Settings`: General/Appearance/Model/Subagents/Skills/Commands/Hooks/MCP/Usage/Data; `Ctrl+,`; сохранить/отменить; проверить EN/RU.
13. Сузить окно <900/≤660/≤540/<360: drawer, inspector overlay, Settings compact/rail, карточки stack, нет горизонтального скролла; Stop label доступен.
14. Пройти keyboard-only: палитра → задача → цикл → вопрос → разрешение → Stop → Settings → закрыть; фокус возвращается.
15. Проверить, что fake-core честно помечен, секреты не видны, «Not checked» не выдано за успех.
16. (Поздняя фаза) capability `interrupt`: Stop → диалог, default graceful; выбрать interrupt → `aborted`/`effect` честные, нет «мгновенно». (Поздняя фаза) `stop_all`: `↻ N` из другой папки и `Стоп всех` с подтверждением.
17. Закрыть окно во время цикла: checkpoint или честный `crashed`/close-timeout при следующем запуске; не «пауза»; Resume только явный.

---

## 19. Решения по клиентскому UX (закрыты в `DECISIONS.md §6`, 2026-12-01)

Все вопросы ниже закрыты владельцем (`D1–D31`, 2026-12-01) без удаления `ask_user`/`stage`:
1. **`stage.total`:** разрешён `null` и label `Этап 2` без `/M`; `N/M` только при известном `total`. `FIXED-BY-DESIGN`
2. **Границы этапов (`D16`):** задаёт только движок/агент (`stage_start`/`stage_finish`); UI только рендерит. `RESOLVED`
3. **Очередь вопросов:** FIFO и один активный в UI (`+N more waiting`). `FIXED-BY-DESIGN`
4. **Таймаут вопроса:** автоподстановки `default` нет; при `stop` pending сохраняется как `cancelled`/`partial:true`. `FIXED-BY-DESIGN`
5. **`Ask` у субагента:** root-only в v0.0.2 (`can_ask_user:false` у критиков/клиентов). `FIXED-BY-DESIGN`
6. **Scope permissions (`D14`, `D22`):** вся сеть default-deny с 4-scope; `allow_project` в `app-data` по `folder_token` с TTL **7 дней** + ручной отзыв (запрещено для `danger`/`secret`/`outside`). `RESOLVED`
7. **Subagent permission broker:** запросы субагента маршрутизируются родителю с явным `child_id`/ролью. `FIXED-BY-DESIGN`
8. **Stage review actions (`D27(c)`):** кнопки `Принять`/`Вернуть` показываются в `0.5 fake` сценариях и скрываются в реальном движке до подключения фазы 6 (`stage-RPC`). `RESOLVED`
9. **MCP (`D29`) и Hooks (`D28`):** MCP запрещён в `read_only`/`waiting_plan`/`read_only`-субагентах (`D29`); HTTP-хуки запрещены в v0.0.2 (`D28`); без движка страница `MCP` показывает `Not connected`. `RESOLVED`
10. **Skills & Commands:** встроенные + `.harness/commands/*.md` с `sha256` trust-gate, без inline-shell и без удалённого маркетплейса. `FIXED-BY-DESIGN`
11. **Usage (`D8`, `D11`, `D30`):** `soft_warning_pct = 80%`, учёт `reviewer`/`arbiter`, при `Not tracked` в `until_stop` обязателен fallback `100` шагов / `60` минут. `RESOLVED`
12. **Уведомления (`D5`):** in-app всегда + системные OS-уведомления только когда окно в фоне / не в фокусе. `RESOLVED`
13. **Существующие страницы Settings (закрыто в `§10.1`/`§10.4`/`§10.11`):** ровно 10 разделов с вложенной секцией `Project Memory` в `Data` (авто-запись `OFF`, cap `200`, `D31`). `RESOLVED`
14. **Глобальный Стоп (`D9`, `D17`) и `interrupt` (`D15`):** `↻ N` в верхнем header/рейле + `Ctrl+K` (`D9`); per-child `Stop subagent` в фазе 6 (`D17`); `interrupt` по `ready.capabilities` с приоритетом `stop.deferred` (`D15`). `RESOLVED`
15. **Persistence & starter-роли в `0.5` (`D27(a,b)`, `D20`):** durable store в `0.5` (`D27(a)`), default роль `implementer` (`D27(b)`), starter-роли только через `Duplicate` (`D20`), `Ctrl+,` открывает `General`. `RESOLVED`
16. **Doc-conflict (закрыт):** `DESIGN.md §8` и `CLIENT-ARCH.md §15.4`/`§16.3` синхронизированы по канону фокуса и `stage`. `RESOLVED`

---

## 20. Следующие шаги (docs only)

1. Root docs обновлены (§1.3); `ask_user`/`stage` — v0.0.2, поздняя фаза, не v2. Дальше — контракты и тесты (`PLAN.md §Test manifest`, `PROTOCOL.md`).
2. Зафиксировать `stage`/`question` в `ARCHITECTURE.md §3` и `FUNCTIONAL.md §3.1` как v0.0.2 (поздняя фаза); канон — `PROTOCOL.md`.
3. Сделано в `PLAN.md`: `ask_user`/`stage` — 0.5 fake / 6 late; `cycle-stage-question` на fake-core и `no-fake-stage` fallback на реальном; `cycle-interrupt` и `global-stop` fake-сценарии.
4. Синхронизировано: doc-conflict §19.18 в `DESIGN.md §8`/`CLIENT-ARCH §15.4` (фокус) и `CLIENT-ARCH §16.3` (`total:null`, статусы, done→passed) исправлены; фокус — заголовок/группа, `1–4`/`Enter`/`Esc` по канону.
5. Все решения §19 (`D1–D31`) закрыты владельцем 2026-12-01 (см. `DECISIONS.md §6`); они сохраняют `ask_user`/`stage`/`interrupt`/`global stop` в v0.0.2 (`0.5` fake / `6` real).
6. После `go` владельца — реализовывать по acceptance §17, не выдавая fake-core за реальный движок; все статусы — `NOT RUN`, пока нет лога. Ранний Stop — graceful; interrupt/global Stop — только фаза 6 с capability.

---

**Итог:** это клиентский UX-контракт, а не отчёт о реализации. `ask_user`/`stage`, `interrupt` и глобальный Stop — обязательны в v0.0.2 (fake-core 0.5; реальный engine — поздняя фаза 6, не v2); ранний Stop — только graceful. Существующие компоненты переиспользуются; всё остальное, что ещё не работает, помечено `[новое]`/`[протокол]` и не выдаётся за готовое.
