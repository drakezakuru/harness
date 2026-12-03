# Sqwidix v0.0.2 — клиентское UX-ревью

**Дата среза:** 2026-11-30. **Редакция 2 (docs only):** разведены ранний graceful Stop и поздний `interrupt`/global Stop, уточнены root-only `ask_user`, фокус/Enter, enum `read_only|ask|full`, 10 страниц Settings, close/crash, narrow/touch и EN/RU. Код не менялся. **Статус:** только документация; ревью статическое: приложение не запускалось, поведение выведено из кода и контрактов.

**Проверено против:** `CLIENT-UX.md` (далее UX), `CLIENT-ARCH.md` (ARCH), `PROTOCOL.md` (PROTO), `SCOPE.md`, `PLAN.md`, `DESIGN.md` (DES), `FUNCTIONAL.md` (FUNC), `SECURITY-BLOCKERS.md`; реальные файлы `harness-app/src/renderer/{shell,components,settings}`, `studio.tsx`, `studio/conversations.ts`, `studio/types.ts`, `harness-app/src/main/index.ts`, `styles/*.css`.

**Короткий вывод.** Текущий клиент — честная локальная демо-студия: чат, diff, палитра, permission-карточка, настройки. Клиента цикла v0.0.2 в нём нет: нет запуска цикла, этапов, вопросов, режима прав, гранта, остановки с семантикой, восстановления после закрытия. Это не «мелкая полировка»: из 4 персонажей трое не проходят главный сценарий вообще.

## 1. Персонажи

### 1.1. First-run (новичок, первый запуск)

**Сценарий:** открыть приложение → выбрать папку → сформулировать цель → запустить работу → понять, что происходит и когда ждать результат.

**Где спотыкается:** в пустом canvas нет CTA «Выбрать папку» — выбор спрятан в sidebar (`LeftSidebar.tsx:78-79`); ввод цели отправляется как обычное демо-сообщение (`Composer.tsx:25-29`, `conversations.ts:72-97`); слова «цикл», «работай 2 часа» не запускают цикл и не объясняют, почему.

**Что видит:** greeting «Harness», быстрые действия «Preview sync / Diagnostics / Node status / Swarm», composer с бейджем «Offline · local simulation», строку «Permission mode: Local» и локальную модель. Это честно, но не отвечает на вопрос «как начать работу».

**Чего не хватает:** карточки запуска (цель, срок, скилл, доступ, снимок), Start-gate, постоянного честного бейджа `Fake core`/`Демо-ядро` (всегда без реального движка, а не только в dev), сохранности `threads/pins/drafts` при reload (`C-UX-012`), объяснения «циклу нужна папка», статуса «Этап N/M · шаг K · время» либо fallback «Шаг N» + «Этапы не переданы (ранний режим)».

**Требование/acceptance:** пустой workspace с CTA; `Start` disabled без цели; карточка показывает ровно normalized draft и исключения снимка; после старта — честный статус. UX C-UX-003/004/010/020/028/031/050, ARCH A3/A14/A19.

### 1.2. Impatient power-user (клавиатура, скорость, несколько папок)

**Сценарий:** `Ctrl+K` → `Ctrl+N` → запуск → steer → Stop → переключение папки/модели без потери цикла.

**Где спотыкается:** `Ctrl+,` не открывает Settings (в `StudioShell.tsx:115` только `/^Key[KNBJ]$/`, нужен `e.code === "Comma"` для RU-раскладки); в палитре нет `Cycle`, `Stop`, `Ask`, `Diff/Rewind`, `Экспорт отчёта` (до закрытия `D4` — только redacted Markdown transcript) и `Settings → <section>` (`CommandPalette.tsx:29-42`), причём в `CommandPalette.tsx:36` алиас `"work for 3 hours работай 3 часа"` висит на legacy `quality` (перехватывает запуск цикла), `CommandPalette.tsx:67-70` закрывает палитру до `entry.run()` (теряя ошибки RPC) и проверяет `entry.id !== "settings"` (ломая возврат фокуса для `settings.<section>` в узком drawer), а вывод 16+ команд при пустом запросе вытесняет Проекты/Задачи на `<360 px`; `SettingsView.tsx:15-33` и `studio.tsx:125` пока на старой IA и `"appearance"` (`settings.general`/`settings.data` упадут в fallback до `UI-02`); нет глобального `↻ N` (это late phase, не ранний дефект); `Stop` в composer срабатывает сразу, а `Stop` в sidebar переспрашивает — две разные модели поведения (`Composer.tsx:67`, `studio.tsx:112-115`); «Steer» лишь добавляет сообщение в демо-тред, очереди и «Queued for the next safe step» нет.

**Что видит:** «Steer» при running, квадрат Stop, статичную плашку `Local`/`Локально`. Узкий экран прячет подпись Stop в контейнере чата ≤445 px (`chat.css:165-167`).

**Чего не хватает:** shortcut `Ctrl+,` (`e.code === "Comma"`); единой `CommandPalette` (отключать `quality` в режиме цикла, показывать ошибки RPC внутри палитры, выносить `settings.<section>` в поиск/нижнюю группу, исправить `!entry.id.startsWith("settings")`, IME-защита на `Enter`, `Esc` возвращает фокус и никогда не стопает цикл, при `Rewind` блокировать `Rollback`, но не просмотр `Diff`); один graceful Stop без permission-карточки; видимая очередь steer; локальный Stop при переключении папки. **Не входит в ранний срез:** диалог «дождаться / прервать сейчас» — это поздняя фаза v0.0.2 (capability `interrupt`), как и глобальный `↻ N`/`Стоп всех` (`stop_all`); их отсутствие в раннем срезе не дефект, а заявленная граница.

**Требование/acceptance:** shortcut `Ctrl+,`; палитра с Cycle/Stop/Ask; один graceful Stop; `Stopping…` до terminal; очередь steer видна; глобальный Stop — late C-UX-112, interrupt — late C-UX-111; ранний Stop — C-UX-110. UX C-UX-015/051/055/092/110; ARCH A8/A12.

### 1.3. Accessibility (screen reader, keyboard-only, 200% zoom, touch)

**Сценарий:** пройти «палитра → задача → цикл → вопрос → разрешение → Stop → Settings» без мыши; услышать смену этапа; понять, что происходит.

**Где спотыкается:** этапов/вопросов нет — главный статус работы не объявляется; транскрипт имеет `role="log"` и `aria-live="polite"` (`ConversationPane.tsx:119`), куда попадает и «Working locally…», поэтому экран может быть шумным; `role="timer"` отсутствует; на coarse pointer Stop имеет min-height 36 px, а не 44 (`chat.css:175`), на ≤445 px остаётся только иконка (`chat.css:167`); `PermissionCard` используется для «остановить пример», «отвязать папку», «сохранить профиль» — screen reader слышит «Permission requested» и «Allow» для действий владельца, а не агента.

**Что видит:** хороший focus-ring, roving tabs, `1–4` в permission-карточке, безопасный фокус на группе, а не на Allow (`PermissionCard.tsx:14-36`); но нет статуса этапа и карточки вопроса.

**Чего не хватает:** `fieldset/legend` + radiogroup для вопроса, фокуса на заголовке вопроса, `role="status"`/`aria-live="polite"` для смены этапа, `role="timer"` без assertive, 44×44 touch-targets, отдельного confirm-диалога для действий владельца.

**Требование/acceptance:** keyboard-only сценарий, focus restore всех overlay, ARIA log/live/timer/radiogroup/group, AA, reduced motion, zoom 200%, touch 44 px. UX C-UX-031/038/093/094/095.

### 1.4. Maintainer/ops (сбои, закрытие, настройка, EN/RU)

**Сценарий:** цикл работает; окно закрыли; приложение упало; нужно найти причину, продолжить с checkpoint, включить/выключить роли и хуки, проверить EN/RU.

**Где спотыкается:** `window-all-closed → app.quit()` без graceful stop и checkpoint (`main/index.ts:69-71`); баннера восстановления, `crashed`/`resume` и diff после checkpoint нет; Settings содержит 10 страниц, но другой IA (Appearance/Workspaces/Resources/Models/Plan/Approvals/Nodes/Usage/Intel/Catalog — `Plan & Conductor` переносится в `Model`, `Intel & Findings`/`Catalog` в `Data`, а Workspaces/Resources/Approvals/Nodes в `General`, `SettingsView.tsx:22-33`), нет General, Subagents, Skills, Commands, Hooks, MCP, Data; нет статуса движка, Retry connection, логов, audit и Data; `Ctrl+,` не работает.

**Что видит:** «Desktop app / SSH configured» в футере, локальные счётчики Usage, честное «No planner connected», но не видит, что цикл был убит закрытием и что шаги после checkpoint могли примениться частично; после close-timeout нет отличия от «паузы».

**Чего не хватает:** close = graceful stopAll + ожидание checkpoint + kill `-pgid` в едином бюджете ≤5 с (`SECURITY-BLOCKERS.md §1 B7`); recovery banner «Остановлено при закрытии; checkpoint шаг N» vs «Связь потеряна; сверьте diff» vs close-timeout «Закрытие не подтверждено»; явный Resume; обязательные 10 разделов Settings с переносом существующих страниц без потерь; deep-link `settings.<section>`; `Ctrl+,` (по коду `Comma` для RU); dirty guard; EN/RU для новых экранов.

**Требование/acceptance:** UX C-UX-060…071/087/114/116, ARCH A17; «paused» не выдавать за crash-recovery.

## 2. Отдельные проверки

### 2.1. Статус функций v0.0.2 (единая шкала)

| Функция | Fake-core 0.5 | Реальный engine | Статус в v0.0.2 | Acceptance |
|---|---|---|---|---|
| `ask_user`/`question`/`waiting_user`/`answer` | обязателен | поздняя фаза 6 | **да**, не v2 | C-UX-108/109, A14 |
| `stage`/`stage.started/finished` | обязателен | поздняя фаза 6 | **да**, не v2 | C-UX-108/109, A15 |
| `stop(interrupt)`/`aborted`/`effect` | fake-сценарий | поздняя фаза 6, capability `interrupt` | **да**, не v2; ранний срез — graceful | C-UX-110/111, A8 |
| global Stop/`Стоп всех` | fake-сценарий | поздняя фаза 6, capability `stop_all` | **да**, не v2; ранний срез — локальный Stop | C-UX-112, A12 |
| per-child stop | не гарантируется | `unsupported` до отдельной работы (`per_child_stop`) | не ранняя (фаза 6) | C-UX-113 |
| Hunk-комментарии в Diff → Steer/черновик | обязателен (read-only UI) | `1..5 core` (фаза 4 real UI) | **да** (`running`-only Steer, host `redact()`) | C-UX-080 |
| Rewind Timeline (3-way `Safe/Unsafe/Ignored`) | обязателен | `1..5 core` (`base` vs `current`, `read_only` lock); `6 late` (`writes.jsonl`, `stage_id`) | **да** (блокер `[P0 OPEN]`: `target_write_seq` в `PROTOCOL.md`) | C-UX-081..083 |
| `Turn Process Folding` и `SubagentRow` (`Running/Ended`) | обязателен | `1..5 core` (фазы 2.5–4); `6 late` (`per_child_stop`, typed `findings`) | **да** (ключ `(agent, stage_id ?? "main", first_seq)`) | C-UX-041..048 |
| Command Palette (`Ctrl+K`) цикла и `Settings → …` | обязателен | `1..5 core` (фазы 4–5); `6 late` (`interrupt`, `stop_all`) | **да** (единая палитра без дублирующего Quick Pick) | C-UX-092 |
| Панель `Usage & Cost` (токены, cache hit rate, бюджет) | `Fake ·` префикс | `1..5 core` (фазы 3–5); этапы при `stage`, `reviewer` по `D11` | **да** (блокер `[P0 OPEN]`: `usage`/`budget.warning` в `PROTOCOL.md`) | C-UX-084 |

### 2.2. Таблица фактов

| Область | Статус | Факт в коде | UX-следствие |
|---|---|---|---|
| `ask_user` | **Нет** | В renderer нет `ask_user`/`waiting_user`/`question` (grep: только `hc-chibi-stage`); роли сообщений — user/assistant/tool/thought/card (`studio/types.ts:4-11`) | Вопрос агента недостижим; `PermissionCard` ошибочно используется для owner-подтверждений. Цель: fake 0.5 + real late 6, root-only |
| `stage` | **Нет** | Нет `stage_id`, `stage.started/finished`; прогресс — `completed/total` демо-треда (`RightTabbedPane.tsx:44-48`) | Нет N/M, итога этапа, «не проверено»; fallback-плашки тоже нет. Цель: fake 0.5 + real late 6 |
| `interrupt` | **Нет** | Только `running:boolean` и `stopThread` (`conversations.ts:67-71`); нет `aborted`/`effect`/`stop.deferred` | Ранний срез: только graceful; interrupt — late 6 + capability `interrupt`; нельзя обещать мгновенность |
| Stop | **Противоречиво** | Composer — мгновенный `stop()`; sidebar — `ask()` с карточкой «Permission requested» (`studio.tsx:112-115`) | Два разных Stop; цель — один graceful `cycle.stop` без permission-карточки (C-UX-110) |
| grant | **Нет** | Нет `cycle.grant/start`, карточки запуска, one-shot/TTL; `permissionMode` — локализованная строка `Local`/`Локально` (`studio.tsx:126`) | Нет Start-gate; пользователь не видит, что разрешает; `Local` — не enum |
| crash/close | **Нет** | `app.quit()` без перехвата (`main/index.ts:69-71`); recovery/resume-строк в UI нет | Закрытие окна молча теряет цикл; после падения нет баннера; close timeout не отличается от «паузы» |
| Settings | **Частично** | 10 страниц, но другой IA: Appearance/Workspaces/Resources/Models/Plan/Approvals/Nodes/Usage/Intel/Catalog; нет Ctrl+,; default — Appearance (`studio.tsx:125`) | Нет General/Subagents/Skills/Commands/Hooks/MCP/Data; нельзя настроить движок, роли, скиллы, команды, hooks, MCP, данные |
| EN/RU | **Частично** | `t(en,ru)` и `document.lang` есть; но window title и `document.title` `Harness Desktop — …` (`main/index.ts:20`, `i18n.tsx:35`), wordmark `Harness` (`LeftSidebar.tsx:64`), `aria-label="Карточка: …"`/`Action` (`InteractiveReplyCard.tsx:59,67`), `выбрать ${path}` (`DiffViewer.tsx:33`), `permissionMode` — переведённая строка | Смешанный язык в окне/скринридере; бренд расходится с Sqwidix; режим прав нельзя сравнить как enum |
| Narrow screen | **Частично** | <900 overlay + `inert` + focus return работают (`StudioShell.tsx:49-75`); chat — container queries: ≤630 прячет folder/offline-long, ≤445 — Stop label; coarse 36 px чат, 34 px иконки, 42 px строки sidebar; Settings CSS 660 / rail 540 | На телефоне Stop теряет видимую подпись (но `aria-label` остаётся) и не добирает 44 px; карточки этапа/вопроса нечего складывать — их нет |

## 3. Проблемы

### R-01 · Blocker · Цикла, этапа и вопроса нет в UI
**Где:** `shell/ConversationPane.tsx`, `studio/types.ts:4-17`, `studio/conversations.ts:83-96`; grep по renderer не находит `ask_user`, `waiting_user`, `stage.started`, `question`.
**Почему это блокер:** главный сценарий v0.0.2 (запуск → этап → вопрос → итог) недостижим; acceptance C-UX-020/028/031 и A14/A15/A19 не могут быть закрыты. Демо-«план» в инспекторе — снимок треда, а не stage-объекты.
**Фикс:** добавить в store `CycleState` и события `question/stage/cycle.*`; компоненты `CycleLauncherCard`, `CycleStatusBar`, `StageCard`, `QuestionCard`, `CycleSummaryCard`; fake-core-сценарии; fallback `Шаг N` + плашка «Движок не передал этапы»; Start без цели недоступен; один активный цикл на папку; `question` root-only, `question_id` в wire.
**Acceptance:** C-UX-003/020/021/028/031/050/108/109, ARCH A3/A14/A15/A19.

### R-02 · High · Stop не имеет одной честной семантики
**Где:** `Composer.tsx:67` (мгновенный stop), `LeftSidebar.tsx:38,93`, `studio.tsx:112-115` (подтверждение через PermissionCard), `conversations.ts:67-71` (demo stop).
**Проблема:** пользователь не понимает, остановится ли текущий инструмент, будет ли checkpoint, что случилось с шагом. Нет `Stopping…`, повторный Stop не блокируется, `aborted/effect` не показываются; два Stop ведут себя по-разному, sidebar-подтверждение читается как разрешение агента. Steer не показывает, что сообщение в очереди.
**Фикс (ранний срез):** один компонент Stop в статус-баре, header и sidebar; один `cycle.stop`, graceful по умолчанию; `Stopping…` + disabled; stop reason и `partial` в итоге; Steer — «Queued for the next safe step» / «Applied at step N»; sidebar Stop не открывает `PermissionCard`.
**Фикс (поздняя фаза 6):** capability `interrupt` → диалог «Дождаться безопасного шага (по умолчанию) / Прервать сейчас (риск)»; `aborted`/`effect`/`stop.deferred`; hard kill — `crashed`; capability `stop_all` → `↻ N` + «Стоп всех» с подтверждением. В раннем срезе этих элементов нет — это не дефект раннего UI.
**Acceptance:** C-UX-023/024/043/055/110/111/112, ARCH A7/A8/A12.

### R-03 · High · Режим прав и грант не видны и не выбираются
**Где:** `studio.tsx:126` — `permissionMode: t("Local","Локально")`; `Composer.tsx:60` — статичный `<span>`; `ModelsPolicySection.tsx:91` выводит ту же строку; `cycle.grant` в renderer отсутствует.
**Проблема:** нельзя выбрать wire-enum `read_only | ask | full` (UI-label `read-only`); нет предупреждения для `full`; нет причины disabled при отсутствии движка; карточка запуска не показывает grant (цель, срок, скилл, доступ, снимок, one-shot). `permissionMode` — локализованная заглушка, не enum; отправлять её как `permission` нельзя.
**Фикс:** enum-селектор (default `ask`, `never` отсутствует), подтверждение `full`, disabled + `Not connected` при отсутствии движка; `CycleLauncherCard` показывает normalized grant и исключения; конфликт `cycle_active` — инлайн, без скрытого старта; Settings/Usage показывают машинное значение.
**Acceptance:** C-UX-050…054/115, ARCH A3/A4/A13.

### R-04 · High · Закрытие/краш не сохраняет цикл и не восстанавливает его
**Где:** `main/index.ts:69-71`; recovery-строк в renderer нет.
**Проблема:** закрытие окна завершает приложение без stop/checkpoint. После перезапуска нет ни баннера, ни «Продолжить с шага N», ни diff после checkpoint. Это прямой риск потери работы и ложного ощущения, что цикл «на паузе».
**Фикс:** перехват `close`/`before-quit` → `stopAll(graceful)`, ожидание checkpoint и kill `-pgid` в едином бюджете ≤5 с (`SECURITY-BLOCKERS.md §1 B7`), затем `app.exit(0)`; на старте reconcile registry + `RecoveryBanner` с последним checkpoint, diff и явным Resume; различать `stopped` (close с checkpoint), `crashed` + wire reason `window_close` (close без checkpoint; `closing_timeout` — UI-ярлык), `crashed` (sidecar crash), `recovering`/`crashed` (host crash); никогда не писать «пауза».
**Acceptance:** C-UX-087/114, ARCH A17.

### R-05 · High · Settings не соответствует обязательной IA
**Где:** `SettingsView.tsx:22-33`; default `openSettings("appearance")` (`studio.tsx:125`); shortcut только K/N/B/J (`StudioShell.tsx:116-120`).
**Проблема:** текущие 10 страниц — Appearance/Workspaces/Resources/Models/Plan/Approvals/Nodes/Usage/Intel/Catalog; нет General (engine/workspace/snapshots/approvals/diagnostics), Subagents, Skills, Commands, Hooks, MCP, Data; нет `Ctrl+,`; нет deep-link `settings.<section>`; dirty guard не общий. Maintainer не может настроить то, что обещает контракт. `PLAN.md` фаза 0.5 теперь перечисляет те же 10 страниц включая Data — расхождение закрыто.
**Фикс:** ровно 10 обязательных разделов incl Data; каждая страница открывается по state/URL; `Ctrl+,`; default General; общий dirty guard и подтверждение потери; секреты только write-only/маска; честные `Not connected`/`Not tracked`; текущие страницы переносятся, не выбрасываются.
**Acceptance:** C-UX-060…071/092/116.

### R-06 · Medium · EN/RU и бренд протекают
**Где:** `main/index.ts:20` (window title `Harness Desktop — Workspace`), `i18n.tsx:35` (`document.title` тот же Harness), `LeftSidebar.tsx:64`, `StudioShell.tsx:135` (`st-rail-label` `Harness`), `ConversationPane.tsx:26,50` (wordmark `Harness`), `InteractiveReplyCard.tsx:67` (`Карточка:`), `InteractiveReplyCard.tsx:59` (`Action`), `DiffViewer.tsx:33` (`выбрать …`), `studio.tsx:126` (переведённая строка вместо enum); wordmark `Harness` при внешнем имени `Sqwidix`.
**Проблема:** смешанный язык в окне, скринридере и legacy-экранах (`InteractiveReplyCard`/`DiffViewer` смешивают язык в EN-сборке); локализованный `permissionMode` нельзя безопасно сравнивать и тестировать; бренд расходится с документами.
**Фикс:** весь собственный текст (включая `InteractiveReplyCard.tsx:59,67` и `DiffViewer.tsx:33`) обернуть в `t()`; режимы — машинные `read_only|ask|full`; `document.title` и window title из одного i18n-ключа; бренд `Sqwidix` во всех компонентах (`LeftSidebar`, `StudioShell:135`, `ConversationPane:26,50`, внутренние пакеты могут остаться `harness`); тест-скан на непереведённые строки в EN/RU.
**Acceptance:** C-UX-090/091/117.

### R-07 · Medium · Узкий экран и touch не добирают контракт
**Где:** `chat.css:165-167` (container ≤445 скрывает текст Stop, а не viewport), `chat.css:175` (coarse min-height 36 px), `app.css:128-131` (иконки 34 px, строки 42 px), Settings `settings.css:133` (CSS 660) и `SettingsView.tsx:35` (rail 540); header с тремя кнопками и бейджем.
**Проблема:** на телефоне Stop теряет видимую подпись (доступное имя остаётся), цели 36/34 px меньше 44; при 200% zoom и 360 px нет доказанного отсутствия горизонтального скролла; карточки этапа/вопроса не реализованы, поэтому их stacking проверить нельзя.
**Фикс:** сохранять текстовую подпись Stop либо `sr-only` + `title`; 44×44 для Stop/Ask/Answer и header-кнопок; composer sticky с max-height ~40vh; тесты 899/660/540/360 и zoom 200%; карточки stage/question — 2 строки/stack.
**Acceptance:** C-UX-058/095/096/097/118.

### R-08 · Medium · ARIA-семантика карточек и live-регионов
**Где:** `ConversationPane.tsx:119` (`role="log"` + `aria-live="polite"`), `PermissionCard.tsx:37-51` + `studio.tsx:96,105,114` (карточка используется для owner-действий), нет `role="timer"`.
**Проблема:** «Working locally…» и каждый tool попадают в live-регион; смена этапа/вопроса не объявляется, потому что их нет; карточка «Остановить пример»/«Отвязать папку» читается как запрос разрешения агенту; таймер не оформлен.
**Фикс:** stage — `role="status"`/polite только на смену этапа; timer — `role="timer"`, не assertive; question — `fieldset/legend`, radiogroup, фокус на заголовке/`legend` (не на первом варианте), `1–4` только переводят фокус, `Enter` подтверждает; permission — фокус на группе/заголовке, не на Allow; отдельный `ConfirmDialog` для действий владельца; permission-карточка — только для действий агента; прогнать keyboard-only и screen-reader сценарий.
**Doc-conflict (закрыт):** `DESIGN.md §8` и `CLIENT-ARCH §15.4` были приведены к канону UX: фокус на заголовке/группе, `1–4` переводят фокус, `Enter` подтверждает, `Esc` не отвечает/не останавливает.
**Acceptance:** C-UX-031/038/093/094/095.

## 4. Что уже сделано хорошо

- Overlay drawer/inspector: `inert` фона, focus trap, возврат фокуса, `Esc` (`StudioShell.tsx:49-75,107-126`).
- Permission: безопасный фокус на группе, `1–4`, Enter, alternative — отказ, а не скрытое разрешение (`PermissionCard.tsx:14-36`).
- Composer: 20k limit, Enter/Shift+Enter, IME-safe, авто-высота, понятная ошибка (`Composer.tsx:15-33,43-45`).
- EN/RU-каркас, `document.lang`, плюрализация, `Intl` для времени; reduced motion; честные «Offline»/«No planner connected»/«Costs are not tracked».
- Settings shell: `<dialog>`, roving tabs, `Esc`, horizontal rail <540 (`SettingsView.tsx:55-152`).

## 5. Приоритет исправлений

1. R-01 (без него v0.0.2 не существует).
2. R-02 + R-03 (Stop и права — вопросы доверия; нельзя выпускать с двусмысленностью).
3. R-04 (потеря работы при закрытии).
4. R-05 (ops не может настроить и проверить клиент).
5. R-06…R-08 (полировка, но входит в Definition of Done).
6. **Открытые UX/архитектурные блокеры Волны 10 (`OPEN` до фаз 1–5):**
   - `[P0 OPEN]` Синхронизация `PROTOCOL.md` / `bridge-contract.json`: `target_write_seq` для гранулярного Rewind (`6 late`, в `1..5 core` только `base` vs `current` и блокировка отката в `read_only`) и wire-поля `usage` / `budget.warning` / `limits.update` (этапы под capability `stage`, `reviewer` под `D11`).
   - `[P1 OPEN]` `StudioDiffViewer.tsx:100,121,126` & `StudioShell.tsx:124`: интерактивность `@@`, `Esc` только на inline-форме с возвратом фокуса на кнопку строки, host `redact()` + `safeRelPath`, Steer строго при `running`, очистка черновика только после `ok:true`.
   - `[P1 OPEN]` Трассировка новых тестов (`cycle-diff-hunk-comments.test.tsx`, `e2e/cycle-diff-steer.spec.ts`, `cycle-rewind-timeline.test.tsx`, `cycle-tool-folding.test.tsx`, `cycle-subagents.test.tsx`, `command-palette-cycle.test.tsx`, `cycle-usage-panel.test.tsx`, `cycle-budget-warning.test.tsx`, `studio-settings.test.tsx`, `e2e/cycle-narrow.spec.ts`, `e2e/cycle-en-ru.spec.ts` — все `NOT RUN`) в `PLAN.md §Test manifest` и `IMPLEMENTATION-BACKLOG.md §13`.

**Ограничение ревью:** это статический разбор, не прогон. Все статусы — `NOT RUN`; severity отражает риск по коду и контрактам, а не измеренный дефект.
