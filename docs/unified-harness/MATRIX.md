# Матрица разрывов: что использовать, что проверить, что оставить своим

[План](PLAN.md) · [Приёмка](ACCEPTANCE.md) · [Реестр векторов](VECTORS.csv) · [Расширения](EXTENSIONS.md) · [Доп. источники](EXTRA-SOURCES.md)

Статическое чтение на `5786f6e`. «Есть» означает найденный код или тест, а не доказанную работу на сервере. «Проверить» — гипотеза, не диагноз. Аналог в другом продукте подсказывает сценарий, но не устанавливает константы, форматы и терминологию Sqwidix. Пути в таблицах — от корня репозитория, номера строк относятся к исходной ревизии.

## B. Проверенные точки прежнего SwarmDeck — необязательные кандидаты на повторное использование

После уточнения D1/D3 старые маршруты проверяются при их выборе. B1–B8 не являются зависимостью прямого запуска. Обозначения U — темы проверки, конкретный порядок задаёт [очередь P](ROADMAP.md).

`B/` = `backend/swarmdeck/`, `H/` = `harness/src/harness/`, `T/` = `harness/tests/`, `D/` = `harness-app/src/`.

| ID | Подтверждено | Разрыв или решение | Проверка |
|---|---|---|---|
| B1 | `B/api/routes/tasks.py:122`, `B/services/tasks.py:570` — задача и проверенный `params.harness_v1` | Проверить всю цепь от клиента до активной ревизии; использовать существующую команду. | U1 A02 |
| B2 | `B/wire/c02_commands.py:43–73`, `B/api/commanding.py:130` — default, три поля контекста и старый хеш | Для пилота явно передавать `execution=harness`, `server_id`, `chat_session_id`, `workspace_revision`; прежние команды оставить воспроизводимыми. | U1 A03 |
| B3 | `B/serve.py:412–431`, `B/runtime/worker.py:179`, `B/services/orchestrator.py:154–175` — адаптер опционален, очередь учитывает его наличие | Показать пользователю, что нет подходящего worker. Задача должна дождаться адаптера, а другие — не застрять. | U1 A04 |
| B4 | `B/runtime/composite.py:44`, `B/runtime/harness.py:223,414`, `harness-remote/src/harness_remote/server_runtime.py:381–391` — `ServerToolPort`, `run_task`/`resume_task` | Проверить вызов реального движка и сохранение всех ограничений при продолжении. Новый RPC пока не обоснован. | U1–U2 A02, A05 |
| B5 | `B/runtime/actuator.py:217`, `B/runtime/own_runtime.py:548`, `B/agents/loop.py:639` — есть отдельный `run_agent` | Установить, для каких ролей он достижим. Перевести новые задачи по одной роли после проверки паритета. | U4 A14, U8 A27 |
| B6 | `B/services/orchestrator.py:160`, `B/services/roy_worker.py:1549,1844`, `B/roy_control/queue.py:450` — отдельная выдача Roy | Сохранить одного владельца `claim`. Проверить, как каждая роль вызывает исполнителя, до отключения прежнего пути. | U4 A13–A16 |
| B7 | **Документация расходится с кодом:** `backend/README.md:70` описывает `SWARMDECK_AGENT_MAX_TOKENS`, но `B/config.py:153–154` отклоняет её; `H/limits.py:97–101` задаёт физический бюджет | Следуем коду и A20. U0.3: отдельная правка README, сверка примеров и теста загрузчика. Сейчас README не исправлен. | U0/U3 A12 |
| B8 | [План 0.1.5.2 §5](../sqwidix-v0.1.5.2/PLAN.md), `H/nextgen_supervisor.py`, [реестр](../../nextgensqx/README.md) — экспериментальные сценарии | Не путать с проверенным фоновым worker. Проверить полезные идеи на общих сценариях до решения об интеграции. | U6–U8 A20–A28 |

## H. Hermes → цикл, память и управление

| ID / вектор | Что есть в Sqwidix | Решение и недостающая проверка | Этап |
|---|---|---|---|
| H1 `LOOP-012` | `H/loop.py:2669`, `T/test_loop.py:24` — ход, инструменты и контрольные точки | Снять порядок фаз при обычном ответе, ранней отмене, инструменте и повторе. Оставить одну реализацию. | U3 A10 |
| H2 `PROV-014` | `H/model.py:428`, `T/test_model_diagnostics.py:93` — задержка, `Retry-After`, дедлайн | Проверить чрезмерную задержку, отмену и разрыв после первой части ответа. Ограничение — остаток времени Sqwidix. | U3 A10 |
| H3 `LOOP-015` | `H/loop.py:2293`, `T/test_z4a_loop_cache.py:322` — отслеживание префикса | Сравнить байты стабильной части до и после изменения файла, сжатия и продолжения; переменную часть оценивать отдельно. | U3 A11 |
| H4 `TOOL-011` | `H/tool_passport.py:116`, `T/test_tool_passport_and_scheduler.py:26` — группы чтений и барьер записи | Проверить вызов из цикла, пересечение путей и поведение при ошибке посередине группы. Независимые записи пока сериализовать. | U3 A12 |
| H5 `MEM-001` | `H/loop.py:1146` формирует актуальную скрытую память при запросе. Hermes использует снимок | Осознанное различие. Сначала измерить стабильность контекста. Снимок на сессию — отдельный эксперимент с явным обновлением и отзывом. | U6 A20 |
| H6 `MEM-011` | `H/memory_inbox.py:129`, `T/test_v0143_z4_memory.py:83` — подготовка предложения навыка | Сравнить создание и изменение; при ошибке пакета прежняя версия остаётся рабочей. | U6 A21 |
| H7 `CRON-004` | `H/cron_schedule.py:370`, `T/test_cron_schedule.py:350–360` — одно срабатывание в повторный час | У Hermes после первого 01:30 допустимо второе 01:30; у Sqwidix — следующие сутки. Сохранить контракт Sqwidix и проверить рестарт. | U6 A22 |
| H8 `PLUG-014` | `H/plugins.py:574`, `T/test_plugins_core.py:305` — упорядоченные преобразования | Проверить предел размера, порядок секций и отсутствие повторной вставки после resume. | U6 A21 |
| H9 `WARP-GW-004/005/008/012` | B1–B4, `backend/tests/integration/test_harness_runtime_pg.py:384` — конкурирующие исполнители | Развести повтор команды, право на попытку и блокировку хода одной сессии. Проверить два клиента, прежний stop и неопределённый результат. | U2 A05–A08 |

## R. River → устойчивость, делегирование, интерфейс

| ID / вектор | Что есть в Sqwidix | Решение и недостающая проверка | Этап |
|---|---|---|---|
| R1 `TV-WARP-08` | `H/children.py:2333` — завершение и отчёт ребёнка | Различать готовность результата и получение родителем. Повторить доставку после рестарта. | U4 A13 |
| R2 `TV-STORE-15` | `H/session.py:1712` — форк с checkpoint и префиксом журнала | Проверить независимость ветки при архивировании родителя, длинную историю и восстановление. | U2 A09 |
| R3 `TV-STORE-04` | `H/cycle_protocol.py:436` — `event_id`, `seq`, типы событий | Сопоставить значимые события, проверить дубли, пропуски, неизвестный тип. Количество событий River не цель. | U2 A07 |
| R4 `TV-IPC-15` | `H/crash_recovery.py:206` — `unknown_outcome` у прерванных вызовов | Проверить два открытия, обрыв после действия до подтверждения; повтор безопасного чтения отличать от неизвестной записи. | U2 A06 |
| R5 `TV-PLAN-10` | `H/zone_worktree.py:179` — сохранение изменённых копий | Исчезла ветка, осталась незавершённая правка, каталог недоступен: понятный отчёт и ручное решение. | U4 A16 |
| R6 `TV-IPC-12` | `D/main/cycle/supervisor.ts:177–186` — при переполнении вытесняется heartbeat, но если его нет, выполняется `push` | Видимый в коде риск роста очереди, не измеренная утечка. Проверить поток без heartbeat, добавить предел и восстановление по снимку, если воспроизводится. | U5 A18 |
| R7 `TV-WARP-07` | `H/children.py:1715,2325` — точки ожидания `join()` | Проверить зависшего ребёнка и внешнюю отмену; определить фактический верхний предел по всей цепи. Срок выводить из бюджета задачи. | U4 A15 |
| R8 `TV-MOD-19` | `H/rust_supervisor.rs:123`, `T/test_rust_profile_supervisor.py`, [профиль 28.11](../harness/ПРОФИЛЬ-СУПЕРВИЗОРА-RUST.md) | Прототип не равен внедрению. Сравнить дерево процессов, завершение потомков, задержку, память и установку. | U7 A24–A25 |
| R9 `TV-CHIEF-01` | `D/renderer/shell/DecisionCard.tsx`, `D/renderer/shell/CycleFeed.tsx` — элементы ленты и решения | Адаптировать идею «нужно ваше решение»: одно действие на актуальный вопрос, воспроизводимое с другого клиента. | U5 A17, A19 |

## P002 · локальная установка (U5, A01)

| ID / векторы | Путь | Решение по [прогону](../sqwidix-v0.1.5.4/WORK.md) |
|---|---|---|
| H10 `CLI-001…005,008` | `H/config.py:882`, `H/cli.py:2360` | Собственный формат TOML и область профиля; не переносим чужую схему и порядок секретов. |
| H11 `CLI-006…007` | `H/cli_parser.py:75,134`, `T/test_cli_non_interactive.py:52` | `run` вместо `chat -q`, собственное решение при ожидании разрешения. |
| R10 `TV-CLI-01…05,14…15` | `H/cli_parser.py:121`, `H/cli.py:2600` | Сохраняем доступность помощи и явный отказ без плагина, не привязываясь к числу команд и кодам чужого CLI. |
| R11 `TV-CLI-06…13` | `H/cli_parser.py:121`, `T/test_installed_package.py:63` | Протокол удалённого управления и специфичные команды River не являются требованиями минимального CLI. |

## P005 · критерии результата

R12 `TV-PLAN-01…04` · U4. [Локальная проверка](../sqwidix-v0.1.5.7/WORK.md) в `H/goal.py:63` и `T/test_phase_h_plan.py:180` опирается на GoalSpec и свежие байты результата. Специфичные для River схемы плана, размера, HTML и публикации не являются контрактом Sqwidix. Основания по каждому ID — в VECTORS.csv.

## P006 · область допуска

R13 `TV-TOOL-01…04` · U3. [Проверены локальные аналоги](../sqwidix-v0.1.5.8/WORK.md) запрета записи в read_only, режимов и сохранения разрешений по ресурсу. Не заявляется воспроизведение всех комбинаций River, перечня классов или количества инструментов.

## P008 · вывод проверок

H12 `TOOL-013` · U3. [Проверен локальный аналог](../sqwidix-v0.1.6.0/WORK.md) в `H/verification.py:248`: размер в байтах, ограниченный контекст и артефакт с очищенным выводом. Чужие пределы MCP и доли окна контекста не перенесены и как результат Sqwidix не заявлены.

<a id="p011"></a>
## P011 · журнал намерений

[Прогон A06](../sqwidix-v0.1.6.3/WORK.md) · `6173691`. H13 `LOOP-001` — адаптирована запись до исполнения в `H/loop.py:3140`, `H/session.py:324`; отказ квитанции прерывает попытку. H14 `LOOP-002` — одно действие за ход, не пакет `role:tool`. H15 `STORE-001…006` — хранилище этой сессии JSONL, не SQLite SessionDB. Причины по каждому ID в [реестре](VECTORS.csv).

<a id="p012"></a>
## P012 · сверка прерванной записи

R14 `TV-STORE-19…20` · U2. Оригиналы описывают состояния запросов и индексы ожидания River, не квитанции файловой системы. [Проверка A06](../sqwidix-v0.1.6.4/WORK.md) относится к собственному контракту `H/crash_recovery.py:207`, `H/loop.py:4908` и не выдаётся за воспроизведение этих векторов.

<a id="p013"></a>
## P013 · граница хода и локальный архив

R15 `TV-STORE-06…09` · U2: форматы архива, hosted-history, страницы и fork-preview River не являются API Sqwidix. R2 `TV-STORE-15`: проверен локальный аналог независимой ветки без SQL fence/chunking/materialize. [Свой A09](../sqwidix-v0.1.6.5/WORK.md) проходит через локальный CLI archive и `resume_task`: история родителя остаётся, старое решение отклоняется, нужен новый вопрос и допуск. Это не реализация форматов River. Граница хода сохраняется в `H/loop.py`, не в текстовом `session_transfer.py`.

<a id="p014"></a>
## P014 · непрерывный курсор и снимок

R3 `TV-STORE-04`: [локальный аналог A07](../sqwidix-v0.1.6.6/WORK.md) проверяет значимые события, типы, пропуск и повтор в собственном цикле, не число вариантов River. R16 `TV-STORE-01…03,05` и `TV-IPC-17…19` — чужие поля, схемы SQL, Focus/SelectThread, peer-window и TRANSCRIPT_STALE не выдаются за API Sqwidix. H16 `WARP-GW-011,013` — finite/native-ticket и реестр asyncio turn-lease не участвуют в локальном упорядочивании; фактическая попытка ограждена текущим sidecar/объектом supervisor. Основания по каждому ID — в [реестре](VECTORS.csv). Свой поток проходит `SidecarProcess → CycleSupervisor → CycleProvider`, без нового запуска. После append recovery-marker старый reader не поддерживает этот журнал — ограничение отката записано в WORK.

<a id="p015"></a>
## P015 · явное уточнение и ephemeral-вопрос

H17 `WARP-GW-014…018`: [локальный сценарий](../sqwidix-v0.1.6.7/WORK.md) использует явный root steer на границе, отдельную follow-up очередь и `/btw`, без подмены на Hermes interrupt/redirect/fan-out и его debounce/media/drain. R17 `TV-LOOP-22…25` — sleep/retire, Stop/epoch, размер HTTP-запроса и heartbeat River не являются квитанцией applied Sqwidix. Принятие отделено от применения по исходному request ID; UI не считает успешный RPC доказательством применения. Часть A08 про отмену относится к P016. Индивидуальные решения — в [VECTORS](VECTORS.csv).

<a id="p016"></a>
## P016 · поколение отмены и фактический выход

[Локальные A08/A25](../sqwidix-v0.1.6.8/WORK.md) · `452ea7f`: host-owned generation отсекает старый stop до выбора нового sidecar. Итоговые normal/death квитанции ждут своих background/timed/child/btw worker, не исполняя pending child queue; model lock освобождён до join. [Профиль трёх процессов](../sqwidix-v0.1.6.8/stop-profile.json) различает живой процесс, zombie при возврате и тестовый reaping. Назначенных VECTORS/REUSE у карточки нет; измерения не заменяют полный performance-гейт и не обещают убийство произвольного Python-потока.

<a id="p017"></a>
## P017 · окно отдельно от локального исполнителя

R18 `TV-PERS-19` — keep-awake через OS inhibition; `TV-PERS-20` — token-triggered persistent compaction River. Ни один не является контрактом закрытия окна, а токенный trigger/ceiling не переносится в A20. Оба индивидуально `na/not_applicable` в [VECTORS](VECTORS.csv), не выдаются за исполненные внешние тесты. [Свой A07](../sqwidix-v0.1.6.9/WORK.md) · `38caf6a`: настоящий Linux Electron close/relaunch возвращает прежний cycle/session/generation и recent history, без нового start/Resume. Финал без findings освобождает executor; findings сохраняет существующий owner triage. [Ресурсный JSON](../sqwidix-v0.1.6.9/window-profile.json) — отдельные PID/PSS/RSS/fd, не полный performance-гейт. Источник после переезда: `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:365–366`; старый путь `infra/projects/reversea/` в реестре ниже исторический, сторонний код не переносился.

<a id="p018"></a>
## P018 · приём независимого запроса не ждёт исполнителя

[Свой C03](../sqwidix-v0.1.7.0/WORK.md) · `616f810`: существующие Desktop per-folder launch и SidecarServer command/worker paths проверены настоящими CLI subprocess и Electron composer. Ответ B приходит до снятия fixture gate A, без изменения checkpoint A; overlap start отклоняется. Новых продуктов/очередей не добавлено, `client_session.py` остаётся owner/server слоем. [Машинный профиль](../sqwidix-v0.1.7.0/responsive-profile.json) — отдельные observations, не performance gate. У карточки нет назначенных VECTORS/REUSE. Более общий scope реплик/решений продолжает P019.

<a id="p019"></a>
## P019 · ID проекта, сессии и owner-решения

H18 `WARP-GW-001,003,021` — [локальные аналоги C03](../sqwidix-v0.1.7.1/WORK.md) · `0f6bf11`: folder/cycle/session/question/permission ID, два проекта с одинаковым файлом и четыре отвергнутых foreign решения. Один исправленный UI boundary — форма ответа keyed by selected question ID вместо title. Это не байтовые namespace, capability actor или два gateway message guards Hermes. `WARP-GW-002,019,020,022` — registry multiplex, policy reload/session pins, Telegram allowlists и unserved route/credential scope не являются Desktop folder switch; индивидуальные основания — [VECTORS](VECTORS.csv). Источник после переезда `infra/lore/reverse/hermes-full-reverse/cleanroom/12-conformance-tests.md:268–270,286–289`, код не переносился. Background pending виден в status, отдельное live discovery остаётся P020; native проверил sequential same-title questions, не искусственную инъекцию background событий.

<a id="p020"></a>
## P020 · общий список и один принятый owner-ответ

R9 `TV-CHIEF-01` и R19 `TV-CHIEF-06,09`: [свои A19/C03](../sqwidix-v0.1.7.2/WORK.md) · `8004c04` — existing rail из трёх задач показывает один вопрос/две квитанции, решение второго trusted окна применяется ровно один раз, stale клиент и reload не повторяют историю. Под существующим lifecycle lock сверяется durable answer, sidecar наблюдает внешний accepted decision, background объявляется после checkpoint и не сбрасывает foreground wait. `TV-CHIEF-07,08,10` — чужие enum/declaration schema, mutable board API и внешние notifications не выдаются за нашу реализацию. Условия каждого ID отдельно в [VECTORS](VECTORS.csv). Источник `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:652,657–661`, сторонний код не переносился. [Машинный профиль](../sqwidix-v0.1.7.2/inbox-profile.json) различает native4, compatibility4 и draft1, не полный suite; optional marker требует согласованного main/engine bundle.

<a id="p021"></a>
## P021 · измеренный ресурсный паспорт и явная квота

R20 `TV-MOD-04`: [локальный аналог C04](../sqwidix-v0.1.7.3/WORK.md) · `563fdb5` — RAM/CPU/swap/project/temp observations с timestamp, temp one-byte fsync receipt отдельно от disk free, EDQUOT/stale до provider. NodeRegistry TTL fail-closed для недостоверных часов; core не импортирует optional distributed. River disk/open-file constants не копировались. `TV-MOD-01,02,03,05,06` — credentials/keys/search/projectors/script receipts, не host passport; основания по каждому ID в [VECTORS](VECTORS.csv). Источник `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:674–679`, код не переносился. [Machine JSON](../sqwidix-v0.1.7.3/passport-profile.json) различает fault injection и healthy executable; веса нагрузки и восстановление очереди остаются P022/P023, не полный performance-гейт.

<a id="p024"></a>
## P024 · одна основная и необязательная лёгкая модель

H19 `PROV-010…013`: индивидуально прочитаны описания Hermes aux parameter rungs/retries/Nous credentials/watchdog (`infra/lore/reverse/hermes-full-reverse/cleanroom/12-conformance-tests.md:304–307`). Они не являются C05 выбором основной/лёгкой модели; `na/not_applicable` по каждому ID с отдельным основанием в [VECTORS](VECTORS.csv). Token ceilings не переносятся вопреки A20, сторонний код не копировался. [Свой C05](../sqwidix-v0.1.7.6/WORK.md) использует existing `model.mini`, effective read-only/complexity gate, route reason и partial return_to_main без автоматического replay; одинаковый Model ID не смешивает endpoints. H08-S05-04/S08-12/S09-05 остаются прежними deferred/needs_decision: 14 существующих helper tests не доказывают полную wiring/принятие этих предложений. Полные сведения и пределы — WORK.

<a id="p025"></a>
## P025 · решение о делегировании и одна задача без помощников

R21 `TV-WARP-01…06`: индивидуально прочитаны River WarpOp/authority_over/action sets/on_behalf/warp-spawn/sibling contracts (`infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:397–402`). Чужие enum, authority ladder и topology не являются C05 selector Sqwidix; отдельные `na/not_applicable` основания — [VECTORS](VECTORS.csv). [Свой C05](../sqwidix-v0.1.7.7/WORK.md): root-only S; owner solo до confirmation/spawn/plan_run, same-task Resume без project policy; доэффектная fsync-квитанция read-only/isolated-request/shared-writer-serial и стоимость проверки/интеграции. M изменяет два файла двумя последовательными coder и проверяет 279/ошибку строки доверенным процессом, не обещая parallel speedup или доказанную независимость по одному brief. Прежние H08-S02-03 и H08-S10-11 остаются accepted/verify_existing; subset/MCP integration и liveness/progress helpers проверены отдельно, не вся внешняя topology/seat-stop wiring. Пределы, simple-profile compatibility и unknown recovery — WORK; сторонний код не переносился.

<a id="p026"></a>
## P026 · короткий child input и актуальный host contract

R22 `TV-WARP-17/18`: River SetParent/SetWaiting/waitingFor UI topology и Chief-of-Staff delegate state/notify/question APIs (`infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:413–414`, invariants 389–390) разобраны по отдельности как `na/not_applicable`, не перенесены в Sqwidix. [Свой P026](../sqwidix-v0.1.7.8/WORK.md): existing normalized brief goal/files/checks и отдельный разговор; request-time effective tools/remaining seconds+steps/result format вне pinned system и saved history; fresh retry/Resume/image-list, workspace-keyed project facts и unknown-role refusal. Installed M: два serial coder готовы, root получает synthetic401, fresh-process Resume видит по одной квитанции и trusted integration 279/line2 без нового child start. Это engine-parent Resume, не произвольно старый UI-tail replay или весь A13 distributed-гейт; existing FakeTransport consumption/attempt tests проверены отдельно. Сторонний код не копировался.

## Полнота и порядок разбора

`review_card` задаёт конкретную карточку P001–P135 для чтения, а не статус выполнения. Раскладка по темам остаётся ориентиром. Сначала разобрать оригинал и область применимости; при ошибке распределения перенести ID в нужную карточку с основанием. Сохранённые решения прежнего обзора находятся в [REUSE.csv](REUSE.csv); порядок проверки лицензий — в [SOURCES.md](SOURCES.md).

Источники: в локальном `infra/projects/reversea/` — `hermes-full-reverse/cleanroom/12-conformance-tests.md` (§6, строки `ID`) и `river-full-reverse/cleanroom/12-conformance-tests.md` (§3, строки `TV-*`, без `I-*`). Смежные тома 00–11 описывают поведение, 13 — чужие дорожные карты, а не очередь Sqwidix. Локальные пакеты не включены в репозиторий продукта.

В [CSV](VECTORS.csv) точный ID и исходная строка для **200 + 219** векторов. Первичное распределение по семейству — это очередь чтения, не обещание реализации. Начальное состояние: **21 ID** привязан к строкам H/R, **398** требуют индивидуального разбора, исполнение всех **419** — `pending`. Векторы H9 объединены по общей задаче. Число векторов не равно числу функций или тестов.

| Этап разбора | Семейства | Что решаем |
|---|---|---|
| U1 · 61 | SEC, API, TV-SEC | Какие проверки границ и совместимости относятся к нашим входам. Специфичное для внешних продуктов исключать с обоснованием. |
| U2 · 61 | STORE, WARP-GW, TV-STORE, R4 | Владение, повторная доставка, сохранение и восстановление. |
| U3 · 107 | LOOP, TOOL, PROV, TV-LOOP, TV-TOOL | Согласованное поведение цикла, модели и инструментов. |
| U4 · 34 | TV-WARP, TV-PLAN | Распределение, изоляция работы, принятие результата. |
| U5 · 62 | CLI, TV-CLI, TV-IPC кроме R4, TV-CHIEF | Управление, доставка статуса, решение пользователя. |
| U6 · 70 | MEM, CRON, PLUG, TV-PERS | Область памяти, включение по необходимости, расписания. |
| U7 · 24 | CHIEF-MOD, TV-MOD | Составные сценарии и поведение процессов под нагрузкой. |

Для каждого ID перед выходом соответствующего этапа: прочитать оригинал, проверить достижимый путь и ближайший тест; выбрать `keep` (уже есть), `adapt` (нужна доработка), `different` (осознанное отличие), `defer` (условие возврата) или `na` (не относится). Указать `matrix_id` и `evidence` — путь, строка, основание и при наличии SHA прогона. `mapped` означает предварительную привязку, `triage` — пока только назначение этапа. Для принятых сценариев `verification` меняется с `pending` на `pass` или `fail` по реальному прогону, для неприменимых — `not_applicable` с объяснением. Изменение источника требует пересверить ID и строку. U8 проверяет, что нет бесхозных решений и принятых обязательных проверок без результата.
