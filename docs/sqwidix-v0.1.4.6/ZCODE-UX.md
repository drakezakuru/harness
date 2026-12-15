# ZCode как UX-ориентир для редизайна Sqwidix Desktop (0.1.4.6 / 0.1.17, раздел B)

**Статус:** материал к макетам, 2026-12-15. **Clean-room:** ZCode — закрытое ПО. Здесь только
наблюдаемые факты о раскладке, поведении, состояниях и подписях. Код, CSS, иконки и ассеты ZCode
в репозиторий не переносятся. Значения цветов сняты пипеткой со скриншотов или прочитаны как
факты темы. В макетах Sqwidix используем свои токены, иконки (lucide уже в проекте) и свои тексты.

Кадры и скриншоты лежат в `zcode-ref/`. Эта папка закрыта `.gitignore` и в git не попадает:

- `zcode-ref/video/f_NN.jpg` — 47 кадров записи `2026-11-30 12-06-59.mp4` (ZCode 4.0.x,
  1920×1080, 9:05). Ключевой кадр примерно раз в 8,5 с, ширина 1280. Таймкоды — в
  `video/timecodes.txt`: `f_NN` ≈ строка `NN-1`.
- `zcode-ref/video/short_*.jpg` — 3 кадра `12-06-53.mp4` (4,5 с). Это окно OBS перед записью,
  ZCode в кадре нет.
- `zcode-ref/prior/` — 4 живых кадра и 21 кадр видео-тура из прежнего реверса 4.0.0
  (`~/Desktop/боты/infra/projects/reversea/ZCODE-4.0.0-REVERSE-2026-11-30/design/screenshots-real/`).
- `zcode-ref/server/` — ZCode **4.2.1**, запущенный на тестовом VPS в Xvfb (раздел 9).

## 0. Источники

| Источник | Что там | Ценность |
|---|---|---|
| `~/Documents/vid/videi/2026-11-30 12-06-59.mp4` | 9 мин живой работы владельца в ZCode: чат, субагенты, вопросы, план, настройки | основной |
| `~/Desktop/боты/infra/projects/reversea/ZCODE-4.0.0-REVERSE-2026-11-30/` | полный статический реверс 4.0.0: `design/DESIGN-SYSTEM.md`, `UI-INVENTORY.md`, `SCREEN-MAP.md`, `SETTINGS-TREE.md`, `FLOWS.md`, токены, 4 живых скриншота и 21 кадр видео | очень высокая. Макеты `design/mockups` — реконструкция, не снимки; их раскладка sidebar не совпадает с живой |
| `~/Desktop/jubilant-octo-pancake-main/docs/разведка/zcode-reverse/REPORT-ZCODE-3.16.2.md` | реверс ZCode 3.16.2 (агентное ядро) | для UX низкая |
| `docs/sqwidix-v0.0.2/OTHER-HARNESSES.md §2` | выжимка по видео: sidebar, субагенты в ленте, composer, Settings → Subagents | вывод «роль = шаблон субагента» |
| `docs/sqwidix-v0.0.2/client/CLIENT-UX.md §10.5` | «полный редактор как в ZCode» для ролей | требование |
| `docs/sqwidix-v0.1.3.9/PROPOSALS.md`, `shots/*` | ZCode-самоаудит: `AskUserQuestion` с превью, `inject_agents_md`, фоновые задачи, плагины; `public-zcode-configuration-guide-SKILL.md` — где в UI настраиваются Skills/Subagents/MCP/Plugins и меню `/` | поведение |
| `~/Desktop/ZCode-4.2.1-linux-x64.AppImage` | текущая сборка. **В задании указан 4.2.0, но на диске только 4.2.1.** Распакован `app.asar`, прочитаны токены темы из `styles-*.css` | токены 4.2.1 |
| `~/Documents/vid/screenshotssss/showreel_zcode_15s.mp4` | 15-секундный ролик, не разбирался (вне задания) | — |
| `~/.zcode`, `~/Desktop/*/.zcode` | рабочие каталоги ZCode владельца; содержимое не читалось (могут быть ключи) | — |

Скриншотов ZCode в виде png/jpg с `zcode` в имени в `~/Documents`, `~/Pictures` и каталогах из
задания нет. Есть только кадры прежнего реверса и папка `~/Documents/vid/screenshotssss`: в ней
много скриншотов без подписей, их не разбирали.

## 1. Каркас окна

```
┌────────────── sidebar ~268px ─────────────┐┌──────────── canvas (скруглённая карточка) ───────────────┐┌─ side pane (по требованию) ─┐
│ [Z] ← →                                    ││ 📁 Название задачи  ···            ⤴ ? ⌨ ▣  – ▢ ✕   ││ ⌄ [вкладка агента ✕] +  ⤢ ▣ │
│ ⊕ New task                       Ctrl+N    ││                                                       ││  лента субагента / план /   │
│ ⏰ Automations                              ││         лента: сообщения, Thought, tool-строки        ││  файл / браузер              │
│ ⊞ Plugin Marketplace                        ││                                                       ││                              │
│ ─────────────────────────────────           ││                  [ ✓ Completed 6/6 ][ 👾 Active 1 ]    ││                              │
│ Task list                       🔍 ≡        ││ ┌──────────── composer (r≈16) ──────────────────────┐ ││                              │
│ Pinned / Projects / Tasks…                  ││ │ Ask for follow-up changes                          │ ││                              │
│ …                                           ││ │ +  ⛉ Full access ⌄  💡Plan      ◌ model Max ⌄  🎙 ⬆│ ││                              │
│ (●) Connect / профиль          📱 ⚙         ││ └────────────────────────────────────────────────────┘ ││                              │
└────────────────────────────────────────────┘└───────────────────────────────────────────────────────┘└──────────────────────────────┘
```

- **Без системной рамки.** Кнопки окна (– ▢ ✕) стоят прямо в шапке canvas или side pane. Слева
  сверху — логотип и навигация назад/вперёд.
- **Canvas — скруглённая карточка** (радиус около 12–16) с отступом примерно 4–6 px от краёв окна
  на фоне sidebar. Фон canvas темнее фона sidebar (4.2.1: canvas `#161616`, sidebar `#2B2B2B`).
  Видео `f_02` и сервер `s07`.
- **Шапка canvas — 48 px:** иконка папки, название задачи (жирное), `···` (меню задачи). Справа
  иконки: поделиться ⤴, помощь ?, терминал, переключатель правой панели ▣.
- **Side pane** появляется, когда открыт субагент, план или файл. Тогда canvas сужается, а
  кнопки окна переезжают в шапку панели (`f_04`, `f_06`). В панели есть вкладки с поиском по
  открытым и недавно закрытым вкладкам (`f_07`: «Search tabs…», «Open tabs», «Recently closed
  tabs»), а также кнопки «развернуть» и «свернуть панель».
- Ширина контента ленты ограничена (`max-w-3xl`, около 768 px). При открытой панели лента
  занимает примерно 52 %.

## 2. Sidebar

Видно на `f_02`, `f_05`, `f_23`, `f_25`, `s07`, `prior/zcode-real-sidebar.png`.

- **Шапка:** квадратный логотип 20 px, стрелки ← →.
- **Первичная навигация** — три строки «иконка 16 + текст 14»: `New task` (справа серый хинт
  `Ctrl+N`), `Automations`, `Plugin Marketplace`. Строка около 36 px, радиус около 8.
  Ховер — подложка на тон светлее (`f_31`: курсор на New task).
- **Разделитель**, затем заголовок `Task list` серым (около 13 px). Справа иконки 🔍 (поиск) и
  ≡ (фильтр или вид). На ховере над группой появляются иконки «вид» и «+» (`f_23`: Projects ⌄ ⋮ +).
- **Группы:** `Pinned` (булавка у каждой строки), `Projects` (сворачиваемые папки с числом:
  `Desktop (2)`; задачи вложены с отступом), `Tasks` в пустом состоянии с текстом «No tasks yet»
  (`s07`), ссылка `Show more`.
- **Строка задачи:** иконка состояния (спиннер — идёт; синяя точка — непрочитано; булавка —
  закреплено), название в одну строку с обрезкой, справа относительное время серым (`now`, `3m`,
  `12h`, `2d`). Если задача ждёт решения, вместо времени стоит зелёный бейдж **«Awaiting
  approval»** (`f_38`, `prior/20`). Выбранная строка подсвечена подложкой с радиусом около 8.
  На ховере справа появляются иконки действий (`f_23`: ветка/архив).
- **Низ:** аватар и имя (или `Connect` без входа), иконка телефона (удалённый доступ), ⚙
  (настройки).
- **Плотность:** строки около 34 px, отступ слева 18, текст 14, время 12.

## 3. Пустой экран («новая задача»)

Видно на `f_44` (`prior/01-noon-break.png`) и `s07`.

- По центру — крупный бледный водяной знак логотипа (линии на 1–2 тона светлее фона).
  Под ним приветствие по времени суток крупным текстом (около 30 px, обычный вес): «Noon
  break?», «Good afternoon! Leave the rest to me.». Больше текста нет, маскота нет.
- Под приветствием — **composer в «большом» виде**, около 670 px шириной:
  - верхняя полоса на тон темнее: `📁 Select project ⌄` (или `Desktop (2) ⌄`) и `+` (новый
    проект);
  - поле ввода с плейсхолдером «Ask ZCode anything, @ to add context, / for commands or
    capabilities»;
  - нижняя строка чипов: `+`, режим доступа, справа модель и отправка.
- Под composer — 4 чипа-подсказки с иконками: `Weekly Summary`, `Error Fix`, `PPT Creation`,
  `Idle-time task`. Это пилюли с обводкой и радиусом около 8, текст 14.
- **Без модели** (4.2.1, сервер): над composer показан баннер «ⓘ No model available. Upgrade or
  set a custom model.» с кнопками `Upgrade`, `Set` и `✕`. Вместо выбора модели в composer стоит
  `Manage models`. Кнопка отправки неактивна: серый круг.
- **Создание проекта** — модалка «Create project»: Project name, Device (This computer), Source
  folders с зоной «Choose folder» («ZCode can read and edit these folders»), кнопки Cancel и
  Create project (`f_46`). Системный выбор папки открывается поверх.

## 4. Лента задачи (идёт работа)

Видно на `f_03`–`f_09`, `f_33`–`f_43`, `prior/21`. На 4.2.1 подтверждено на сервере: `t15`–`t25`, `t28` (см. конец документа).

- **Сообщение пользователя** — пузырь справа: подложка на тон светлее, радиус около 12, без
  аватара.
- **Ответ ассистента** — обычный текст без пузыря, по левому краю, markdown: заголовки, списки,
  inline-код в серых плашках, таблицы.
- **Служебные строки** — компактные однострочники «иконка + серая подпись + приглушённая деталь»:
  - `Thought 3 seconds ⌄` — разворачивается в блок рассуждения: серый текст, левая вертикальная
    линия, своя прокрутка (`f_03`);
  - `Thinking …` и `Reasoning` — пока идёт: строка с бегущим серым текстом;
  - `Ran 3 commands`, `Ran <описание>`, `Explored 24 items, Ran 70 commands, Chan…` —
    свёрнутые группы инструментов;
  - `Skill agent-worklog ⌄` — разворачивается в карточку с превью (`f_04`);
  - `Worked for 6s >` — итог хода над ответом, с разделительной линией (`f_02`);
  - `Stopped` — ход остановлен (`f_33`);
  - **`Working 4s`** — последняя строка, пока агент работает: анимированная иконка-«шестерёнка
    из точек» и секундомер.
- **Субагенты прямо в ленте:** строка `👾 Explore  Search filesystem for bridge2api`. Иконка —
  цветное «лицо» агента, имя окрашено в цвет агента (бирюзовый у Explore), задача написана
  серым. Пока агент запускается — `SubAgent … Pending`. Клик по строке открывает ленту субагента
  в side pane: сверху промпт в сворачиваемой карточке, «Using zakapi/model», дальше та же
  грамматика строк (`f_04`, `f_38`). Остановка — строки `Stop task agent_… Stopped` (`f_40`).
- **Плавающие пилюли над composer** (по центру, над полем ввода):
  - `✓ Completed 6/6` — прогресс todo; клик открывает поповер списка с зачёркнутыми пунктами
    и зелёными галочками (`f_05`);
  - `👾👾 Active 2` / `Completed 7` — стопка аватаров субагентов и счётчик;
  - `☰ In progress 11/13` — в панели субагента.
- **Кнопка ↓** («к концу») — круглая, по центру над composer, появляется при прокрутке вверх.
- **Миникарта слева от ленты:** вертикальные штрихи на левом поле — навигация по сообщениям
  (`f_05`, `f_08`).

## 5. Вопрос и подтверждение (approval) — в composer, не в ленте

Видно на `f_38` и `f_47` (`prior/20-permission-plan.png`). На 4.2.1 сняты: вопрос — `t16`, permission на правку файла с пятью вариантами — `t18`/`t26`, план — `t33`/`t34`, Full access — `t32`.

- Когда агент спрашивает, **composer превращается в карточку вопроса**: она встаёт на его место
  внизу. В ленте над ней строка `? Asking questions`, после ответа — `Asked 2 questions`.
  - Шапка: серый чип-тег (`Цель`) и вопрос жирным, справа `‹ 1/2 ›` (листание вопросов).
  - Варианты — строки «чекбокс + жирный заголовок + серое пояснение». Выбранная строка
    подсвечена подложкой. Последняя строка — «Enter your answer…» для своего ответа.
  - Низ: ⓘ «Use Tab / arrow keys to choose, then Enter or Space to select», кнопки `Dismiss`
    (контурная) и `Continue` (белая залитая).
- **Подтверждение плана:** в ленте карточка `Plan`. В ней превью с градиентным затуханием,
  кнопка-пилюля `View full plan →` и иконка «копировать». План полностью открывается в side
  pane как документ. Composer заменён карточкой **`Permission required` + `Implementation
  plan`**: `1. Approve — Exit plan mode and start implementation.`, `2. Enter your answer…`,
  `Dismiss` и `Submit`.
- В sidebar у задачи в это время зелёный бейдж «Awaiting approval».

## 6. Composer

Видно на `f_02`, `f_09`, `f_32`, `f_36`, `f_39`, `s07`.

- Контейнер с радиусом около 16 и тонкой обводкой. Фон на тон светлее canvas
  (4.2.1: `#2B2B2B` на `#161616`).
- Плейсхолдер меняется по состоянию: «Ask ZCode anything…» (новая задача), «Ask for follow-up
  changes» (задача ждёт), «**Keep typing to queue follow-up changes**» (агент работает:
  сообщения встают в очередь).
- **Нижняя строка слева направо:**
  - `+` — вложения и контекст;
  - **режим доступа** — чип с иконкой щита и шевроном. Цвет зависит от риска: `Full access`
    оранжевый, `Ask before changes` нейтральный. Меню (`f_32`): `Plan mode`, `Ask before
    changes — Ask before file changes`, `Autonomous mode — Ask when there's risk`, `Full access
    — Run with fewer confirmations`. Выбор Full access открывает модалку «**Enable full
    access?**»: три пункта с иконками (Files and folders / Terminal commands / Network and
    apps), предупреждение, чекбокс «I understand the risks…», `Cancel` и красная `Confirm`.
    Хоткей переключения — `Ctrl+Shift+M` (тултип «Switch mode», `f_36`);
  - `💡 Plan` — чип включённого plan-режима (появляется рядом);
  - справа: спиннер статуса, **модель** `deepseek-v4.1-flash-1017` и серый уровень `Max ⌄`,
    микрофон 🎙, кнопка **отправить/стоп**. Отправка — круг со стрелкой ↑, серый, пока поле
    пустое. Во время работы — белый квадрат «стоп».
  - **В узком composer** (открыта side pane) чипы сворачиваются до иконок: щит без текста,
    лампочка без текста (`f_04`, `f_39`).
- **Выбор модели** — двухуровневый поповер (`f_09`). Слева список провайдеров: иконка куба,
  имя, серый бейдж `API`; внизу `Manage models`. Справа модели выбранного провайдера: поиск
  «Search models…», бейджи `Vision`, ✓ у текущей. Внизу `Effort Max` с хоткеем `Ctrl+T` и
  градиентный слайдер (зелёный → голубой). После переключения — тост «Switched from … to …».

## 7. Настройки

Видно на `f_10`–`f_30`, `prior/08`–`19`.

- **Отдельный режим окна, а не модалка.** Слева — та же колонка sidebar: `← Back to workspace`
  (кнопка-плашка), поле `Search settings`, затем группы с серыми заголовками:
  - **Basics:** General, Appearance, Model settings, Browser Use, Computer Use, Remote devices,
    Keyboard Shortcuts;
  - **Agent capabilities:** Personalization, Behavior and tools, Memory, Subagents, Plugins,
    MCP Servers, Skills, Commands, Hooks;
  - **Data and statistics:** Data sync, Usage stats, Project Management, Archive management,
    Shares.
  У каждого пункта иконка 16, текст 14. Активный пункт — подложка с радиусом 8. Свёрнутые
  пункты показывают тултип справа (`f_17`).
- **Справа — canvas-карточка** с заголовком страницы около 30 px жирным, отступ слева около
  80 px. Под заголовком серый абзац-описание. Ширина контента около 830 px.
- **Грамматика строки настроек:** карточки-группы с радиусом около 12 и тонкой обводкой. Внутри
  строки «жирный заголовок 14 + серое описание 13–14» слева и контрол справа (select около
  190 px, toggle, числовое поле с суффиксом `px`, кнопка `Save`). Строки разделены 1 px линией.
  Секция внутри страницы — подзаголовок 16 жирным плюс серое описание (`f_15`: «Interface
  Setting», «Code settings»).
- **Toggle** — белый трек с чёрным кружком (вкл.) или тёмно-серый трек (выкл.). Акцентного
  цвета нет.
- **Основная кнопка** — белая залитая с чёрным текстом (`+ Add provider`, `+ New`, `Save`).
  Вторичная — контурная или серая.
- Страницы (кратко):
  - **General:** Language; Interface mode (Coding / Office); Proactive task suggestions;
    Inherit system terminal profile; Terminal font; HTTP Proxy; уведомления (звук, mobile push);
    Hide to tray; Keep computer running; Data storage path; Onboard → `Open onboarding`.
  - **Appearance:** App theme (System/Dark/Light); UI font size `14 px`; Light/Dark code theme
    (GitHub Light/Dark, Vitesse…); Show line numbers; Wrap long lines; Code font size.
  - **Model settings:** две колонки внутри карточки. Слева Providers и Custom providers
    (точка-статус: зелёная — работает, серая — выкл., оранжевая — требует внимания). Справа
    форма провайдера: имя + toggle + `···`, Base URL, API format (select «Anthropic messages
    (/v1/messages)»), API key с «глазом», Model list (`+ Add model`; строка модели с бейджами
    `1M`, `Vision`, иконками тест/правка/удалить и toggle). Модалка «Edit model settings»:
    Smart configuration, Model ID, Context window, Max output tokens, `Advanced settings ›`,
    `Reset form`, `Cancel` / `Save`. Тост внизу: «✓ … saved».
  - **Personalization:** одно большое textarea с пользовательскими инструкциями, счётчик
    `3 KB / 100 KB`.
  - **Memory:** скоуп-селектор `🖥 This computer · User ⌄`, карточка Workspace Memory с toggle.
  - **Subagents:** скоуп-селектор, `Subagents 13`, поиск справа, `Installed 11 items`, `⟳`,
    `+ New`. Строка: цветной аватар-«лицо» 24 px, имя жирным, бейджи `Inherit` и `5 tools`,
    описание в 2 строки, toggle, корзина. **Редактор** (`f_30`): хлебные крошки «Subagents ›
    debugger», Description, Allowed tools («Custom allowed tools ⌄» + сетка 3×3 чекбоксов
    Read/Grep/Glob/Bash/Edit/Write/WebFetch/WebSearch/TodoWrite; у опасных — красная точка),
    System prompt (textarea), Inject AGENTS.md (toggle), `🗑 Delete` (красный текст) слева,
    `Save` / `Cancel` справа.
  - **Skills:** скоуп, `Skills 173`, поиск, `Installed 157`, `··· ⟳ + New`. Строка: иконка,
    имя, однострочное описание с обрезкой, toggle, корзина.
  - **Plugins / MCP Servers / Commands / Hooks** — тот же шаблон «список карточек + toggle»
    (`prior/14`, `prior/15`).
  - **Usage stats:** чип `App usage`; полоса KPI (Total tokens / Peak tokens / Longest session /
    Current streak / Longest streak); heatmap активности синими квадратами; `Last 7 days /
    Last 30 days` (сегмент-контрол); график «Daily token trend chart» с легендой и тултипом;
    Model usage. Состояние загрузки: «Computing usage — Reading local app session history…» в
    пунктирной рамке.
  - **Project Management:** таблица проектов (чекбокс, имя, бейдж `Folder missing` оранжевым,
    путь серым, устройство, число задач, «2 months ago»).
  - **Shares:** «Loading…» в карточке.

## 8. Визуальный язык

Цвета ниже — замеры пипеткой на скриншоте 4.2.1 (`server/s07`, `s03`–`s06`) и токены темы,
прочитанные из CSS 4.2.1. Это факты для ориентира, не значения к копированию.

| Роль | Значение (тёмная тема) | Где видно |
|---|---|---|
| Фон sidebar и рамки окна | `#2B2B2B` | `s07`, пипетка |
| Canvas (лента, настройки) | `#161616` | `s07` |
| Composer: поле | `#2B2B2B`; верхняя полоса «Select project» и баннер `#212121`; обводка около `#363636` | `s07` |
| Текст основной | `#F5F5F5` | заголовок, пункты |
| Текст вторичный | около `#909090`–`#959595` | плейсхолдер, описания |
| Текст приглушённый | около `#676767`–`#7B7B7B` | `Task list`, хинты, время |
| Основная кнопка | белая `#FFFFFF`, текст чёрный | Next, Login, Save, Continue |
| Акцент | **нет синего акцента в хроме**: монохром. Цвет только у статусов: success зелёный (тема `#46BF72`), warning оранжевый (`#FF8A30`, «Full access», «Folder missing»), destructive красный (`#FF5C5C`, Confirm, Delete) | |
| Цвета агентов | 9 оттенков по хэшу имени (бирюзовый, фиолетовый, оранжевый, синий, красный, розовый…) | `f_29` |
| Онбординг | правая половина — тёмно-синий `#001D3D`-подобный бренд-фон | `s04` |

- **Токены темы 4.2.1** (факты): у `zai-dark` — background `#161616`, card/popover/input
  `#2b2b2b`, secondary `#363636`, border `#ffffff1a` (10 % белого), surface `#ffffff0d`,
  primary белый, success `#46bf72`, warning `#ff8a30`, destructive `#ff5c5c`. Есть темы
  `dark`/`light` (neutral + sky) и `zai-dark`/`zai-light` (монохром). `--ui-font-size: 14px`.
- **Типографика:** системный sans (на Linux — Noto Sans). UI — 14 px; мета — 12–13 px;
  заголовки страниц настроек — около 30 px жирным; приветствие пустого экрана — около 30 px
  regular. Веса 400/500/600. Код — моно 12–13 px.
- **Радиусы:** 8 — строки и кнопки, 12 — карточки и поповеры, 16 — composer, диалоги и canvas.
  Пилюли и аватары — круглые.
- **Обводки вместо теней:** тонкие линии около 10 % белого. Тени только у поповеров и модалок.
  Модалка затемняет и размывает фон (`f_12`, `f_32`).
- **Иконки:** линейные, 16 px, тонкий штрих (в стиле Lucide). Почти все действия — иконки с
  тултипом, текстовые кнопки — только у основных действий.
- **Плотность:** строки 34–36 px, отступы 8/12/16/24. Много воздуха вокруг ленты и
  composer, плотный sidebar.
- **Движение:** спиннеры у задач в sidebar, «шестерёнка из точек» у `Working`, анимированные
  аватары субагентов. Переходы короткие (около 150 мс).

## 9. Наблюдения на сервере (ZCode 4.2.1 в Xvfb)

См. раздел «Наблюдения на сервере» в конце документа.

## 10. Сравнение с текущим Sqwidix Desktop

База сравнения: `harness-app/src/renderer` (StudioShell, LeftSidebar, Composer,
ConversationPane, `cycle/components/StartCard.tsx`, `styles/tokens.css`) и e2e-скриншот
`harness-app/dist/e2e-results/studio-home-and-inspector-controls-fit-the-1280×800-viewport/home-en-1280.png`.

Каркас (sidebar + canvas-карточка + composer + чипы-подсказки) у Sqwidix **уже близок**. Токены
`zai-dark` в `styles/tokens.css` взяты из прежнего реверса. Разница — в деталях и в поведении.
Именно её владелец видит как «не похоже».

| # | Пункт | ZCode | Sqwidix сейчас | Что менять |
|---|---|---|---|---|
| 1 | Запуск задачи | Отправка сразу запускает работу; параметры — чипы composer | Отдельная форма **Start cycle** (`StartCard.tsx`): цель, пресет, режим, срок, реальный режим / симуляция; кнопки `Cycle` и `Send` | Убрать форму. Одна кнопка ↑ (круг). Срок — необязательный чип «⏱». Пресет — через `/` |
| 2 | Чипы composer | Чип-меню «⛉ Full access ⌄» с описаниями режимов, модалка подтверждения для Full access; модель как текст + `Max ⌄` | Нативный `<select>` «ask» (системный вид), счётчик контекста `≡ 0`, `Local review ⌄` | Свой popover-чип режима (4 режима с подписями, цвет по риску); модель — текстовый чип с двухуровневым поповером; убрать счётчик контекста из composer (в правую панель) |
| 3 | Над composer | Только плавающие пилюли прогресса (`Completed 6/6`, `Active 2`) | Строка «⚙ Fake core · Network: denied» без контейнера | Статус ядра и сети — в шапку (бейдж справа) или в баннер, как «No model available». Над composer — только пилюли todo и субагентов |
| 4 | Пустой экран | Водяной знак, одно приветствие, composer с «Select project», 4 чипа-подсказки | Маскот, крупное «Harness», приветствие и абзац-подсказка | Убрать название и абзац; оставить одну строку приветствия. Маскот — опционально и мельче или в водяной знак. В composer — полоса проекта сверху |
| 5 | Sidebar | New task / Automations / Plugin Marketplace; `Task list` с поиском и фильтром; группы Pinned/Projects/Tasks; время справа; бейдж «Awaiting approval»; профиль и ⚙ внизу | New thread / Nodes and diagnostics / Command Palette; Projects → «Choose folder»; Threads | Переименовать в задачи; «Nodes and diagnostics» убрать в настройки; Command Palette — только хоткей. Добавить время, спиннер, точку непрочитанного и бейдж «ждёт решения» в строку |
| 6 | Субагенты | Строка в ленте (цветной аватар + имя + задача), клик открывает вкладку в правой панели; пилюля «Active N» | Нет живого вида субагентов в ленте; роли — поле формы | Строки субагентов + вкладки правой панели; роли — в Settings → Subagents (редактор как в §7) |
| 7 | Вопрос / approval | Карточка заменяет composer: варианты, своё поле, `‹1/2›`, Dismiss / Continue; бейдж в sidebar | Карточки и формы в ленте / инспекторе | Перенести `ask_user` и approval в «composer-карточку» |
| 8 | Служебные строки | Однострочники `Thought 3s ⌄`, `Ran 3 commands`, `Worked for 6s`, `Working 4s` | `step-card` с рамкой у каждого шага | Без рамок: иконка + серый текст, раскрытие по клику, группировка команд |
| 9 | Кнопки | Почти всё — иконки 16 с тултипом; основные — белые залитые; вторичные — контурные; акцента нет | Текстовые кнопки с рамкой, ховер подсвечивает рамку синим `--accent` (legacy `style.css`) | Отказаться от синего ховер-бордера; ввести 3 вида кнопок: primary белая, secondary контур, ghost-иконка |
| 10 | Настройки | Отдельный режим: «← Back to workspace», поиск, 3 группы, карточки-строки «заголовок + описание ⟷ контрол» | `SettingsView` с секциями; есть Models / Usage / Nodes / Intel | Привести к сетке Basics / Agent capabilities / Data; одна грамматика строки; скоуп-селектор «Этот компьютер · Пользователь» |
| 11 | Палитра | Sidebar `#2B2B2B` светлее canvas `#161616` | Токены: sidebar `#202020`, canvas `#161616`, composer `#232323` | Сверить с 4.2.1: sidebar и composer около `#2B2B2B`, полоса проекта `#212121` (если нужна визуальная близость) |
| 12 | Шапка | Иконка папки + название + `···`; справа 3–4 иконки | «New task · Local studio», бейдж «Offline · local simulation», 👁, счётчик файлов | Бейдж режима сократить до иконки-индикатора с тултипом |

## 11. Приоритизированный список изменений для макетов

**P0 — без этого «не похоже»:**

1. Убрать StartCard: Enter или ↑ сразу запускает. Режим, модель и срок — чипы. Цель — это само
   сообщение.
2. Composer по образцу §6: контейнер r16, чипы `+`, режим доступа (popover из 4 режимов, цвет по
   риску, модалка для «Полный доступ»), модель + уровень, 🎙 (опц.), круглая ↑ / ■. Плейсхолдер
   по состоянию, очередь follow-up во время работы.
3. Лента без рамок (§4): пузырь пользователя справа, ответ — текст; служебные однострочники;
   `Работает 12с` внизу; `Работа заняла 6с ›` над ответом.
4. Вопрос и approval — карточка на месте composer (§5) + бейдж «Ждёт решения» в sidebar.
5. Пустой экран (§3): одно приветствие, composer с полосой проекта, 4 чипа-подсказки. Без
   заголовка «Harness» и абзаца.

**P1:**

6. Субагенты: строка в ленте с цветным аватаром (у Sqwidix свой chibi-набор), пилюля «Активно
   N», вкладки субагентов в правой панели с поиском вкладок.
7. Sidebar: New task / Automations / Plugins; Task list с поиском и фильтром; группы
   Закреплённые / Проекты / Задачи; время, спиннер, непрочитанное.
8. Todo-пилюля `✓ 6/6` с поповером списка; план — карточка с затуханием и «Открыть план →» в
   правой панели.
9. Настройки: режим окна с «← Назад к работе», поиск, 3 группы, строка-карточка; редактор
   субагента (Описание, Разрешённые инструменты 3×3 с красной точкой у опасных, Системный
   промпт, «Подмешивать AGENTS.md», Удалить / Сохранить / Отмена).

**P2:**

10. Палитра и детали: sidebar светлее canvas, монохромные кнопки, тонкие обводки, без синего
    ховера; toggle «белый трек — чёрный кружок».
11. Выбор модели — двухуровневый поповер (провайдер → модели, поиск, бейджи, слайдер «усилие»).
12. Usage stats в стиле KPI + heatmap (A20: время и шаги, без токенов — у Sqwidix свои метрики).

**Макеты к согласованию (как в DRAFT B.4):** пустой экран; идёт задача с двумя субагентами и
открытой правой панелью; вопрос / approval в composer; Settings → Subagents (список +
редактор). В дополнение — меню режима доступа и модалка «Полный доступ».

## Наблюдения на сервере (ZCode 4.2.1, тестовый VPS `amazon-kokoleka`, 2026-12-15)

**Как запускали.** Вход по ssh без пароля (`BatchMode`). AppImage 4.2.1 скопирован через rsync в
`~/zcode-lab/` и распакован `unsquashfs` в `~/zcode-lab/app`. Окружение изолировано:
`HOME=~/zcode-lab/home`, Xvfb `:131` 1440×900, `-nolisten tcp`, openbox, `AppRun --no-sandbox`.
Через apt доставлены `imagemagick`, `x11-utils`, `x11-apps`, `x11vnc` и шрифты Noto. Порты
наружу не открывались, VNC не запускался. Ключи и пароли не вводились. Управление —
`xdotool`, снимки — `import -window root`, цвета — гистограммы областей (`convert … histogram`).

**Кадры** (`zcode-ref/server/`):

| Файл | Экран |
|---|---|
| `s00-start.png`, `s01`, `s02` | **Экран входа:** окно без рамки на размытом сине-сером фоне; карточка около 384×388, радиус около 16, фон около `#1B1B1B`; логотип 64 px; «Welcome to ZCode» / «Log in to Z.AI to start using ZCode»; белая `Login with Browser`, контурная `Use API key`, ссылка «切换到中国»; внизу мелко «By signing in, you agree to our Terms of Service and Privacy Policy» |
| `s03-apikey-screen.png` | Вход по ключу: select провайдера (`Z.ai`), поле «Enter API key» с кнопкой-ссылкой `Get API Key`, `Continue` (неактивна, серая), `Cancel`, **`Skip for now`**. Ключ не вводился, нажато «Skip for now» (это не вход и не регистрация) |
| `s04-after-skip.png` | Онбординг 1/3 «What do you do?»: сетка 2×6 карточек-профессий (иконка + текст + радио справа; выбранная — светлее, с белой обводкой и галочкой), белая `Next`, серая `Skip`. Справа половина окна — тёмно-синий бренд-фон, «Simple, Fast, Vibe-Ready!». Прогресс — три штриха вверху |
| `s05-onb-step2.png` | 2/3 «Choose your UI mode»: две карточки-радио Coding mode / Office mode с описаниями, `← Back` |
| `s06-onb-step3.png` | 3/3 «Personalize your work assistant»: чекбокс-карточки «Enable Workspace Memory», «Migrate conversations (from Claude Code)», `Get started`. Ничего не включали |
| `s07-main-empty.png` | **Главный экран без модели:** sidebar (New task, Automations, Plugin Marketplace; Task list; Projects; Tasks — «No tasks yet»; внизу `Connect`, 📱, ⚙); приветствие «Good afternoon! Leave the rest to me.»; баннер «No model available. Upgrade or set a custom model.» с `Upgrade`, `Set`, `✕`; composer с полосой «Select project», плейсхолдером «Ask ZCode anything, @ to add context, / for commands or capabilities», чипами `+`, `✋ Ask before changes ⌄`, `Manage models`, серой ↑; 4 чипа-подсказки |
| `s08-hover-automations.png` | Ховер строки sidebar: подложка на тон светлее, радиус около 8 |
| `s09-mode-menu.png` | **Меню режима доступа** (поповер над чипом, около 255×255, радиус около 10): `Plan mode — Plan before editing.` / разделитель / `Ask before changes — Ask before file changes.` ✓ / `Autonomous mode — Ask when there's risk` / `Full access — Run with fewer confirmations.`; иконки 💡 ✋ ⛉ ⛉; заголовок 14, подпись 12 серым |
| `s10-plus-menu.png` | Ховер `+` (кнопка получила подложку); меню не открылось, без проекта вложения недоступны |
| `s11-select-project.png` | Поповер проекта: поиск «Search projects or devices», «No matching projects», `Create project`, `New remote connection…`, `Work outside a project` ✓ |
| `s12-manage-models.png` | `Manage models` открывает режим настроек на странице Model settings: Providers (`Z.ai`, `Start Plan` с оранжевыми точками), «Connection mode: Select», карточка «Coding Plan — Not connected» с белой `Connect to Z.ai`, промо-карточка «For Individuals US$18.00+» с синим градиентом. Видно полное дерево настроек 4.2.1 — оно совпадает с 4.0 (§7) |

**Пипетка (тёмная тема, 4.2.1):** sidebar `#2B2B2B`; canvas `#161616`; полоса проекта и баннер
`#212121`, обводка баннера около `#363636`; поле composer `#2B2B2B`; текст `#F5F5F5`; плейсхолдер
около `#959595`; заголовки групп sidebar около `#676767`–`#909090`; кнопка отправки без текста
`#555555`–`#959595`; логотип — белый на почти чёрном.

**Первая сессия: что пошло не так.** На `amazon-kokoleka` было около 1,3 ГБ свободной памяти: `/tmp` был занят чужими файлами, swap нет. После открытия Model settings сервер на 45 минут перестал отвечать по ssh, и OOM-killer убил нашу сессию. Координатор освободил память (около 18 ГБ стало доступно), и вторая сессия прошла без сбоев. Свободная память всё время держалась на уровне 17–18 ГБ.

### Вторая сессия: модель-заглушка, лента, approval, настройки, светлая тема

**Как получили модель без входа и без ключей.** На `127.0.0.1:18555` запущена заглушка на stdlib Python (`~/zcode-lab/zmock.py`). Она отдаёт `/v1/models`, `/v1/messages` (SSE в формате Anthropic: блоки thinking, text, tool_use) и `/v1/chat/completions` (SSE в формате OpenAI). Ответы идут по сценариям: заглушка ищет подстроку в последнем сообщении пользователя. Путь в интерфейсе: «Use API key» → **Skip for now** → ⚙ → Model settings → `+ Add provider` → **Create custom provider** (`t02`–`t06`). Base URL `http://127.0.0.1:18555/v1`, формат «Anthropic messages», ключ-метка `sk-mock-not-a-secret` (это не учётные данные). Модель `mock-coder`, контекст 200K. ZCode сам показал «Smart configuration matched». **Вход в Z.ai для кастомного провайдера не нужен.** Реальные ключи не читались и не вводились.

**Инструменты, которые ZCode передаёт модели** (из первого запроса, `thinking: adaptive`): Agent (`subagent_type`), AskUserQuestion, Bash, Read, Edit, Write, TodoRead/TodoWrite, EnterPlanMode/ExitPlanMode, WebFetch, Skill, SendMessage, TaskStop, Cron*, OffPeak*, инструменты сессий (List/Read/Create/Fork/SendTo/Wait/Interrupt/Rename/Open Session, SetSessionPinned/Archived), ListProjects, ListModels, WaitForMcpServers, ReadTopicResource. Субагенты по умолчанию запускаются **в фоне**: см. настройку «Always run subagents in the background», `u08`.

**Кадры второй сессии** (`zcode-ref/server/`):

| Файл | Экран |
|---|---|
| `t01-after-skip` | Главный экран без модели, такой же, как `s07` |
| `t02-add-provider` | Каталог провайдеров: карточки BigModel, Z.ai, **Create custom provider**, Kimi, MiniMax, DeepSeek, Alibaba, Xiaomi и другие |
| `t03`–`t05` | Форма кастомного провайдера: Name, Base URL, API format (select), API key. Диалог `Add model`: id, контекст, «Smart configuration matched» — зелёная плашка |
| `t06-provider-ready` | В списке провайдеров «New provider» с зелёной точкой; модель `mock-coder 200K` |
| `t07`–`t13` | Создание проекта: поповер проекта → `Create project` → модалка (имя, «Source folders: demo [Primary]», `Add folder`) → системный GTK-диалог выбора папки |
| `t14-discovery` | Модалка **«Trust this folder?»** при первом запуске в новой папке: `Cancel` и `Trust folders and create` (белая). Папка — наш собственный demo |
| `t15-discovery` | Первый ответ: строка «Worked for 1s», текст. Проект `demo-shop` появился в sidebar |
| `t24-working-reading` | **Идёт работа:** строка `Reading cart.py` (бегущий текст), внизу `Working 3s`; плейсхолдер composer меняется на «Keep typing to queue follow-up changes», кнопка отправки становится белым квадратом «стоп» |
| `t25-working-todo-pill` | Над composer по центру пилюля `In progress 0/4` (todo) |
| `t16-question-card`, `t18a` | **AskUserQuestion вместо composer:** чип-заголовок `Discount`, вопрос, `‹ 1/2 ›`; нумерованные варианты «жирный label + серое описание»; выбранная строка на подложке `#404040`; последняя строка «Enter your answer…»; ⓘ-подсказка про Tab/стрелки; `Dismiss` (контурная) и `Continue` (белая). В sidebar у задачи бейдж **Awaiting approval** (зелёный текст на тёмно-зелёной пилюле), вместо времени — спиннер |
| `t17-subagent-pane` | Клик по строке субагента открывает правую панель: вкладка субагента, «Using New provider/mock-coder», карточка промпта, та же грамматика строк, «Worked for 17s», результат |
| `t18-permission-edit`, `t26-permission-wide` | **Permission required на Edit:** в ленте строка `✎ Editing 🐍 cart.py +2`. Карточка вместо composer: «Permission required», строка `✎ Awaiting approval cart.py +2`, пять вариантов: 1 `Allow — Allow only this time`, 2 `Always allow in this project — Do not ask again for the same file operation`, 3 `Allow and switch to [⛉ Autonomous mode ⌄] — New sessions in this project will also use this mode.` (режим — синий выпадающий чип), 4 `Deny — Reject it for now`, 5 «Tell the model what to do instead…». Внизу ⓘ «Use Tab / arrow keys to choose, then press Enter to confirm» и белая `Confirm` |
| `t19-diff-preview` | **Diff в правой панели:** вкладка `cart.py Diff`, хлебные крошки `demo › src › cart.py`, переключатель «Source preview», `Open ⌄`. Слева в панели — дерево файлов с поиском. Добавленные строки на фоне `#223623` |
| `t20-task-done` | Итог: markdown-ответ с таблицей; карточка «1 file changed +2 −0» с `Undo`; пилюли над composer `✓ Completed 4/4`, `1 file changed +2 −0`, `👾👾 Finished 2`; в дереве файлов маркер `M` |
| `t21-todo-popover` | Поповер todo: пункты зачёркнуты, зелёные галочки |
| `t22-agents-popover` | Поповер субагентов: «Scan price handling — Completed 17s», «Check test coverage — Completed 13s» |
| `t23-worked-expanded` | «Worked for …» раскрыт: строки инструментов (`Edited cart.py +2`). Под ответом действия: копировать, 👍, 👎, повторить; время 5:48 PM |
| `t28-model-picker` | Итог после Deny: ответ, таблица, пилюли `Completed 4/4` и `Finished 2`. Открыт **выбор модели**: поповер «New provider API ›», поиск «Search models…», `mock-coder ✓`, блок `Effort On` (Ctrl+T) с градиентным слайдером (зелёный → синий) и белым ползунком |
| `t29-newtask-slash` | **`/`-меню:** поповер над composer шириной во весь composer, заголовок `COMMANDS` капсом; строки `/goal`, `/workflow`, `/compact`, `/init`, `/site-analytics`… «имя белым + описание серым»; активная строка на подложке; внизу ⓘ «Type to search commands, skills, or agents» |
| `t30-at-menu` | **`@`-меню:** заголовок `PLUGINS`; цветные иконки плагинов (Plugin Creator, Skill Creator, ZCode Guide, PDF, Presentations…), имя и описание мелким серым; внизу ⓘ «Type to search plugins, files, or conversations» |
| `t31-mode-menu` | Меню режима на 4.2.1 такое же, как `s09`. На пустом экране видна полоса над composer: `demo-shop ⌄`, `master ⌄`, `+`, чекбокс `worktree` справа |
| `t32-full-access-modal` | **«Enable full access?»** (⚠ в заголовке): «Tasks can perform the following actions without asking…»; вложенная карточка из трёх строк с синими иконками: Files and folders, Terminal commands, Network and apps; предупреждение мелким серым; чекбокс «I understand the risks and take responsibility for my data security.»; `Cancel` и **`Confirm` — приглушённо-красная, неактивна, пока чекбокс не отмечен**. Нажат Cancel |
| `t33a-plan-chip` | Включён Plan mode: в composer рядом с режимом появляется отдельный чип `💡 Plan` |
| `t33-plan-run` | **План:** в ленте `Thought 1 seconds`, текст, карточка `Plan` (иконка-документ, кнопка копирования) с превью и затуханием, белая пилюля `View full plan →`. Composer заменён карточкой: тег `Permission required` + `Implementation plan`, `‹ 1/1 ›`, `1. Approve — Exit plan mode and start implementation.`, `2. Enter your answer…`, `Dismiss`, `Submit` |
| `t34-plan-pane` | План открыт в правой панели как документ. Вкладка `Plan ×` и `+`; в шапке панели `⌄` (список вкладок), `⤢` (развернуть), переключатель панели. Лента сжимается до ≈640 px |
| `t35-task-context-menu` | ПКМ по задаче в sidebar: Move to group ›, Pin task, Rename task, Archive task, Mark as unread / Open in File Manager, Copy path, Copy task path, Copy log path, Copy session ID, Go to config / View model trajectory / Report issue |
| `u01`–`u22` | **Все разделы настроек 4.2.1** (см. ниже) |
| `u23-subagent-new` | Редактор субагента: хлебные крошки `Subagents › New subagent`; Scope `This computer · User ⌄`; Name* (плейсхолдер `code-reviewer`), Color — 8 цветных «лиц» (оранжевый, красный, оранжево-красный, зелёный, бирюзовый, синий, фиолетовый, розовый), Model `Inherit ⌄`; Description*; Allowed tools `Default all permissions ⌄`; System prompt*; тумблер «Inject AGENTS.md»; `Save` (неактивна) и `Cancel` |
| `v01`–`v03` | **Светлая тема** (Ctrl+Shift+L): редактор субагента, Appearance, рабочее пространство с планом и правой панелью |

**Настройки 4.2.1, по разделам.** Каркас один: слева навигация с группами Basics / Agent capabilities / Data and statistics, сверху `← Back to workspace` и «Search settings». Контент — колонка около 830 px по центру, H1 около 30 px жирным. Строки сгруппированы в карточки `#2B2B2B` с разделителями: заголовок 14, описание 13 серым, контрол справа (select около 190 px, тумблер, поле `14 px`).

- **General** (`u01`): Language, Interface mode (Coding/Office), Proactive task suggestions, Inherit system terminal profile, Terminal font (+`Save`), HTTP Proxy.
- **Appearance** (`u02`, `v02`): App theme (Light/Dark/System), UI font size 14 px; Code settings: Light/Dark code theme (GitHub Light/Dark), Show line numbers, Wrap long lines, Code font size 12 px; Code preview.
- **Browser Use** (`u03`): Enable browser control, Default browser (Built-in), Open HTML files…, Ignore certificate errors, Import Chrome sign-in state, Clear built-in browser cache.
- **Computer Use** (`u04`): на Linux только оранжевая плашка-предупреждение «Computer Use is unavailable here».
- **Remote devices** (`u05`): Hide device names, Reconnect automatically; пустое состояние «No remote device connections yet» с `+ New connection`.
- **Keyboard Shortcuts** (`u06`): таблица Command / Keybinding / Scope / Actions; клавиши — серые kbd-плашки, ✎ и 🗑. Ctrl+K — Command Center, Ctrl+, — настройки, Ctrl+B — sidebar, Ctrl+Shift+L — тема, Ctrl+J — терминал, Ctrl+Alt+B — side pane, Ctrl+Shift+[ / ] — задачи.
- **Personalization** (`u07`): большой textarea «Add custom instructions…», счётчик `0 KB / 100 KB`, `Save` и `Cancel`.
- **Behavior and tools** (`u08`): Tool search (select), Enhanced Find and Grep, Token budget reminder, Always run subagents in the background, Reply language, Interaction behavior (Queue / Guide).
- **Memory** (`u09`): Workspace Memory (тумблер).
- **Subagents** (`u10`, `u23`): Installed (пустое состояние в пунктирной рамке, `+ New`); Built-in: `general-purpose` (синее «лицо», чип `All tools`) и `Explore` (бирюзовое, `7 tools`), справа select `Default ⌄`.
- **Plugins** (`u11`): вкладки-сегменты `Plugins 16 | MCP 6 | Skills 19`, `Browse plugin marketplace`, `Add ⌄`; список встроенных: крупная цветная иконка, имя, описание, тумблер.
- **MCP Servers** / **Skills** / **Commands** / **Hooks** (`u12`–`u15`): одинаковый шаблон — scope-селектор `This computer · User`, счётчик, поиск справа, «Installed N» с ↻ и `+ New`, пустое состояние в пунктирной карточке, ниже группы от плагинов. У MCP-строки цветная точка статуса: зелёная — подключён, красная — «You are not signed in».
- **Data sync** (`u17`): «Migrate data», пустое состояние «No connected devices» с `Connect remote device`.
- **Usage stats** (`u18`): 5 KPI-плиток (Total tokens, Peak, Longest session, streaks), heatmap активности по месяцам, переключатели Daily / Weekly / Cumulative, график «Daily token trend» (синяя линия).
- **Project Management** (`u19`): поиск, `All projects ⌄`, `Sort by Last active ⌄`; таблица Project / Device / Sessions / Last active с чекбоксами.
- **Worktrees** (`u20`), **Archive management** (`u21`: Auto-archive, Archive retention, список архива, красная ссылка «Permanently delete all»), **Shares** (`u22`: «Sign in to manage your shares», `Sign in`).

**Пипетка второй сессии.**

| Элемент | Тёмная | Светлая (`v03`) |
|---|---|---|
| Canvas / правая панель | `#161616` | `#F8F8F8` |
| Sidebar | `#2B2B2B` | `#ECECEE` |
| Выбранная строка sidebar | — | `#E1E1E2` |
| Пузырь пользователя | `#282828` | `#ECECEC` |
| Карточки (plan, вопрос, permission, «files changed», пилюли) | `#2B2B2B` | `#FFFFFF` |
| Подсветка выбранного варианта в карточке | `#404040` | — |
| Composer | `#2B2B2B` | `#FFFFFF` |
| Акцентная кнопка (`View full plan`, `Confirm`, `Continue`) | белая `#FFFFFF`, чёрный текст | чёрная `#000000`, белый текст |
| Добавленная строка diff | `#223623` | — |
| Текст / вторичный | `#F5F5F5` / `#909090`, `#676767` | `#171717` / `#A2A2A2` |

**Вывод для дизайна Sqwidix.** Акцентный цвет в ZCode — это инверсия: белая кнопка на тёмной теме, чёрная на светлой. Цвет несёт только статус: зелёный — успех и ожидание approval, красный — опасность, синий — ссылки и режимы. Карточки отделяются от canvas только тоном (`#161616` → `#2B2B2B`), без теней и почти без обводок. Все «решения» (вопрос, permission, план) появляются **на месте composer**, а не модалкой. Исключение — Full access и Trust folder: это настоящие модалки с затемнением.

**Чего нет.** Пилюля `Active N` с запущенными субагентами на сервере не застала момент: субагенты заглушки заканчивают работу за секунды. Она есть в видео (`f_05`, `f_37`). Поповер поиска вкладок правой панели, вход Z.ai, Automations и Plugin Marketplace (без входа) не снимались.

**Остановка.** В конце остановлены ZCode, Xvfb `:131`, openbox, x11vnc (`-localhost :5931`) и заглушка; проверено, что процессов не осталось. На сервере оставлен каталог `~/zcode-lab`: приложение, профиль с настройками заглушки, demo-проект, `zmock.py`, снимки в `shots/`. Удалить можно командой `rm -rf ~/zcode-lab`. Повторный запуск — по `env.sh`, порт заглушки 18555 только на 127.0.0.1.
