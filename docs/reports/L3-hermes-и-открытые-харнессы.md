# 03 — Hermes и открытые харнессы: что взять

Дата: 2026-11-29. Режим: только чтение + интернет. Дополняет `server/06-реестр-фич.md` (46 фич): здесь — уровень **модуль → API → file:line → куда именно в наш код**.

**Поправка к заданию:** заявленного пути `harness/code/rooms/researcher/source/**` не существует. Реальные reference-копии: `/home/deck/Desktop/jubilant-octo-pancake-main/licensed/hermes/{agent,gateway,tools}/` — 13 модулей, 4780 строк, MIT © 2025 Nous Research + `PROVENANCE.md`. Полный снимок ядра — `licensed/hermes-reverse/repo/` (2595 `.py`, коммит `f301e86`, 2026-11-02).

## Источники

| Система | URL | Лицензия (проверено 29.11) | Что смотрел |
|---|---|---|---|
| Hermes Agent | github.com/NousResearch/hermes-agent | **MIT** | 13 reference-модулей локально + дерево |
| OpenCode | github.com/anomalyco/opencode (`sst/opencode` → 301) | **MIT** (`raw…/dev/LICENSE` = 200) | `permission/policy.ts`, `schema/agent.ts`, `schema/permission.ts`, `tool/plugin/subagent.ts`, `session/subagent-depth.ts` |
| DeepSeek Harness | github.com/deepseek-ai/deepseek-harness | **MIT** | `docs/subsystems/subagent.md` (789 строк), `guard/repeat-tool-reminder`, `guard/timeout-policy`, `compaction/compaction-tool-result-pruner`, `spill/` |
| OpenHands Agent SDK | github.com/OpenHands/software-agent-sdk | **MIT** | `sdk/subagent/{scope,registry,schema}.py`, `sdk/security/{confirmation_policy,risk}.py` |
| OpenHands | github.com/OpenHands/OpenHands | **MIT** | Electron + ACP-мультибэкенд (обзор) |
| Deep Agents | github.com/langchain-ai/deepagents | **MIT** | `middleware/async_subagents.py`, `middleware/filesystem.py` (178 КБ) |
| LangGraph | github.com/langchain-ai/langgraph | **MIT** | `types.py` — `interrupt()` :983, `Command(resume=)` :913 |
| SWE-agent | github.com/SWE-agent/SWE-agent | **MIT** | `agent/history_processors.py`, `agent/reviewer.py` |
| Gemini CLI | github.com/google-gemini/gemini-cli | **Apache-2.0** | `loopDetectionService.ts`, `tools/jit-context.ts` |
| Codex CLI | github.com/openai/codex | **Apache-2.0** | `execpolicy/README.md`, `protocol/src/approvals.rs`, `core/src/safety.rs` |
| Claude Code | code.claude.com/docs/en/sub-agents | **проприетарный** — только идеи | frontmatter, глубина 3, 20 параллельных |

11 систем, 10 с проверенной лицензией.

## A. Из reference-копий Hermes

| # | Фича | Откуда | Что даёт | Куда у нас | S/M/L |
|---|---|---|---|---|---|
| H01 | HMAC-capability handle | `subagent_lifecycle.py:64,392,335,340` | Подпись `HMAC(secret,"id\|parent\|created_at")`; подделка → `UNKNOWN`. Пофайловые проверки типов | `src/hermesrooms/session.py:66,270,283,291` — **уже есть**; в боевой транспорт — `server_children.py:51` (только в памяти) | S |
| H02 | Versioned enum + retention | `:36,:29 _TERMINAL_RETENTION=3600,:347 _cleanup_locked,:387 result_hash` | Чистка **только** записей с готовым result; `result_hash` — sha256 канонического дампа | `session.py:38,347` — enum есть, retention и hash **нет** | S |
| H03 | Отказ вместо расширения прав | `:219 _REQUEST_REJECTIONS,:408-416` | Запрос с расширением toolset родителя → ошибка, явно и в одном кортеже | `children.py:24` — идея есть, валидации контракта запроса нет | S |
| H04 | Scoped provider registry | `provider_registry.py:27,71,101,112,123,129,134,161` | `merged(scope)`, `generation` для кэшей, `restore_registration` CAS по идентичности | `src/hermesrooms/registry.py:21-108` — **реализовано полностью**; боевой — `/etc/swarmdeck/models.json` + `model_orchestrator` | S (свести) |
| H05 | YAML skill bundles + mtime | `skill_bundles.py:27,38,49,82,114` | mtime **каталога** ловит удаления; битый YAML → None + warning; `reload_bundles` → `{added,removed,unchanged,total}` | `src/hermesrooms/skills.py:99-275` — **порт почти полный**; боевой — `skills.py:100 SkillBook` (другая модель) | S |
| H06 | Durable delivery + честные маркеры | `delivery_ledger.py:188,270,310,368,449,508,537` | `pending→attempting→delivered/failed`; `owner_pid+started_at` (защита от reuse); `attempts` тратится только на реальную отправку | `src/hermesrooms/delivery.py:15-373` — почти порт; **нет** `record_crash_left_reply` (:288) | S |
| H07 | Bounded readiness | `readiness.py:19,23,63,72,84,97` | read-only URI + `PRAGMA query_only` + `closing()`; disk 90% → degraded; «счётчики, никогда значения» | `src/hermesrooms/readiness.py:71` — порт есть, в `/healthz` **не встроен** | S |
| H08 | Versioned JSON control socket | `control_socket.py:28,34,61,148,201,273` | Один запрос на соединение; `umask 0o177` **до** bind; **никогда не TCP** — ACL ФС и есть auth | `src/hermesrooms/control.py:18-124` — порт; в боевом сокета нет | S |
| H09 | Unclean-exit sentinel | `lifecycle_ledger.py:39,111,156,222,266,298` | Identity по `create_time`, не `start_time`; `PRAGMA quick_check(1)` **только** после грязной смерти (~2 с на 500 МБ) | `handoff.py:94,107,259,275,301` — решено иначе; взять идею quick_check | M |
| H10 | Execution policy с digest | `hosted_room_execution_policy.py:12,21,41,71,87` | Подписывает **target**, проверяет **приёмник**; `set(value) != _POLICY_FIELDS` отбивает лишние поля | `src/hermesrooms/policy.py:41-113` — порт; боевой `harness/execution_policy.py:62,70` — другое | S |
| H11 | Platform registry с ленивой загрузкой | `platform_registry.py:43,191,230,200,208,396` | `check_fn` (PASSIVE) отделён от `ensure_deps_fn` (ACTIVE) — статус-экран не пип-инсталлит | `src/hermesrooms/registry.py:139-151` — порт | S |
| H12 | Profile routing по специфичности | `profile_routing.py:67,74,102,133,174` | `2·guild+4·chat+8·thread+16·user`; явная привязка к боту (иначе Telegram DM `chat_id==user_id` уводит в чужой профиль) | `src/hermesrooms/routing.py:29-119` — порт | S |
| H13 | Daemon-пул, не держащий выход | `daemon_pool.py:23,26,38` | Стандартный `ThreadPoolExecutor` регистрирует воркеры в `_threads_queues`, atexit их join'ит → зависший воркер вешает выход | `src/hermesrooms/tools.py:12` — есть; `harness/` использует `concurrent.futures` напрямую | S |
| H14 | Три-стейт сверка доставки | `stream_consumer.py:330,360,367,382,799,805` | «Успешный вызов ≠ доставка»: draft-кадр **не** считается; `delivered_final_matches` → `True/False/None` | `src/hermesrooms/stream.py:52-98` — компактный порт (269 vs 973 строк); сверки **нет** | M |

## B. Из открытых харнессов

| # | Фича | Откуда | Лин. | Механика | Куда у нас | S/M/L |
|---|---|---|---|---|---|---|
| W01 | **Алгебра прав** | OpenCode `permission/policy.ts:37,54,63,71,107,112` | MIT | Четыре конструктора: `override` — слои; `restrict` — **монотонный deny**, который `fallback` не отменяет; `fallback` — урегулировать `ask`; `evaluateAll` — решётка `deny>ask>allow` | `safety.py:119 needs_confirmation` — только «спросить/не спросить», **эффекта `ask` нет** | M |
| W02 | Ruleset агента с дефолтами | `schema/agent.ts:26` | MIT | Дефолт — уже правила: `*.env` → **ask**, `*.env.example` → allow. Данными, не кодом | `children.py:15 ROLES` — статический frozenset, без ресурсов и `ask` | M |
| W03 | Глубина по `parentID` | `subagent.ts:32`, `subagent-depth.ts:11` | MIT | `subagent_depth` (default 1) считается **подъёмом по parentID** — поле можно подделать, цепочку нет; `model: override ?? agent ?? parent` | `session.py:254,273`; `children.py:65` — своя глубина верна, но нет запрета «primary как ребёнок» | S |
| W04 | **Advisory loop-guard** | DeepSeek `guard/repeat-tool-reminder` | MIT | Точные повторы (аргументы **независимо от порядка свойств**), пороги `[3,5,8]`; `restartCountAfter:[wait_agent]` — наблюдающие вызовы **сбрасывают** счётчик; **никогда не блокирует** | `anti_lazy.py` — контракт промпта, детектора нет (grep = 0) | S |
| W05 | Loop-detector на 3 уровнях | Gemini `loopDetectionService.ts:29-31,65,175,195` | Apache-2.0 | `TOOL_CALL_LOOP_THRESHOLD=5` (sha256 name+args); `CONTENT_LOOP=10`/`CHUNK=50` (chanting); LLM после 30 ходов | там же | M (начать с W04) |
| W06 | **Symlink-resolve + перекрытие rm** | Deep Agents `filesystem.py:383,424,555` | MIT | Проверяется и запрошенный путь, и **resolved symlink-цель**; для рекурсивного rm — анализ `anchor` vs цель, всё остальное fail-closed | `safety.py:89,95` — нормализация есть, **resolve symlink и перекрытия нет** | M |
| W07 | Superset-запрет инструментов | OpenHands `subagent/scope.py:35,66` | MIT | `missing_from(parent,child)` → отказ с **диагностикой, каких прав не хватило** | `children.py:24` — пересечение молча | S |
| W08 | Декларативная префикс-политика shell | Codex `execpolicy/README.md` | Apache-2.0 | Starlark `prefix_rule(pattern, decision, match/not_match)`; `match`/`not_match` валидируются **при загрузке** — это unit-тесты политики | `safety.py:95 danger_reason` — императивно | M |
| W09 | Confirmation по риску, UNKNOWN отдельно | OpenHands `security/risk.py:12`, `confirmation_policy.py:36` | MIT | `ConfirmRisky{threshold, confirm_unknown}` — UNKNOWN **не** сравнивается по порядку | `safety.py:119` — циферблат, UNKNOWN не выражен | S |
| W10 | Async-субагенты с фоновыми уведомлениями | Deep Agents `async_subagents.py:192,249,1289` | MIT | Состояние в state графа; отмена `waiting` = активного run нет; отменяются `superseded_run_ids`; модели **запрещено** `sleep`/poll | `server_children.py:161` — блокирующий wait | L |
| W11 | `interrupt()` как resumable-исключение | LangGraph `types.py:983,913,664` | MIT | Узел → `GraphInterrupt`; возобновление **переисполняет узел с начала** | `handoff.py:301,259` — наш resume строже (сверяет unknown, не переисполняет) | — (не берём) |
| W12 | JIT-подгрузка контекста каталога | Gemini `jit-context.ts:12` | Apache-2.0 | При обращении к пути подгружается `GEMINI.md` из подкаталогов **внутри trusted roots**; ошибка не валит операцию | `AGENTS.md` только на старте | M |
| W13 | **Усечение head+marker+tail** | DeepSeek `compaction-tool-result-pruner` | MIT | Трим **только** при сработавшем триггере; голова 4096 + «middle pruned» + хвост 1024, порог 8192; **оригинал остаётся в session log** | `loop.py:294` — заменяет **всё** тело маркером + первая строка ≤300 | S |
| W14 | Spill: большой текст вне контекста | DeepSeek `spill/` | MIT | `maxInlineTokens` opt-in; модели — превью + локатор + инструкция; сбой хранилища → оригинал остаётся inline | `loop.py:301` — локатор есть, **инструмента достать нет** | S |
| W15 | Кооперативный таймаут инструмента | DeepSeek `guard/timeout-policy` | MIT | Лимит из **конфига инструмента**; отмена через `exec.signal`, ждём settle, затем внятная ошибка | `actions.py`/`tools.py` — таймауты есть, per-tool контракта нет | S |
| W16 | Гистерезис истории окон | SWE-agent `history_processors.py:215` | MIT | С конца: для каждого файла запоминаем «окно видели», старые окна того же файла → `Outdated window with N lines omitted` | `loop.py:294 keep_groups` — без понятия «тот же файл» | S |
| W17 | Reviewer-retry с бюджетом | SWE-agent `reviewer.py:184,533,611` | MIT | `max_attempts`; отдельно `exit_cost` — упёрлись в деньги, а не в задачу | `limits.py:169,203` — **семантика уже лучше** (различает причину) | — |

## Топ-10 «копировать первыми»

| № | Что | Откуда | Почему первой | Куда | Размер |
|---|---|---|---|---|---|
| 1 | **Алгебра прав** (W01) | OpenCode MIT | Единственный **структурный** пробел: `safety.py:119` не умеет «монотонный deny, который не отменить одобрением». Усиливает B31+B37 | новый `policy.py` рядом `safety.py`; `guard_reason` остаётся жёстким полом | M |
| 2 | **`record_crash_left_reply`** (H06) | Hermes MIT | `delivery.py` — почти порт, но без этой ветки: процесс убит между записью ответа и `record_obligation` → ответ есть, обязанности нет | `delivery.py:173` рядом | S |
| 3 | **Advisory loop-guard** (W04) | DeepSeek MIT | Детектора повторов нет вообще; `restartCountAfter` — ровно для `wait_agent`. Аддитивно, не блокирует | `loop.py` — хук после инструмента | S |
| 4 | **Symlink + перекрытие rm** (W06) | Deep Agents MIT | `ln -s /etc ./link` проходит `outside_workspace`; перекрытие deny — готовая логика | `safety.py:89,95` | M |
| 5 | **Три-стейт доставки** (H14) | Hermes MIT | «Успешный вызов ≠ доставлено»: finalize может нести устаревший preview. Усиливает B40 | `stream.py:98` рядом | M |
| 6 | **Readiness в `/healthz`** (H07) | Hermes MIT | Порт написан и покрыт `real_scenario.py`, но **не подключён**. Работа почти нулевая | healthz-роут | S |
| 7 | **`policy_digest` обязательным** (H10) | Hermes MIT | У нас подпись и проверка в одном месте; Hermes разделяет target/приёмник | `policy.py:50` | S |
| 8 | **Superset-проверка с диагностикой** (W07) | OpenHands MIT | Сейчас отсутствие права падает позже невнятной ошибкой | `children.py:65 spawn` | S |
| 9 | **head+tail вместо полной замены** (W13) | DeepSeek MIT | `loop.py:294` теряет весь вывод; хвост обычно содержит ошибку | `loop.py:294-301` | S |
| 10 | **`quick_check(1)` после грязного старта** (H09) | Hermes MIT | `handoff.py:301 recover` различает died/unknown, но не проверяет целостность хранилища | `handoff.py:301` | S |

**Почему не F01/F02 из 06:** там async-handles стоят первыми, но у нас `server_children.py:126` уже даёт spawn + идемпотентный ключ + `capability_handle`. Разрыв не в «ручках», а в **фоновой доставке результата** — это новое состояние в графе (W10, L) и упирается в A7 (нет лимита детей).

## Не берём

| Что | Откуда соблазн | Пункт | Почему |
|---|---|---|---|
| **`interrupt()` с переисполнением узла** | LangGraph W11 | **B30**, B21–B23 | При возобновлении **переисполняет узел с начала** — внешние эффекты повторятся. Наш `continuation_for(reconcile_before_continue=True)` именно этого избегает |
| **`allow` на `.env` через пользовательское правило** | OpenCode | B1, B2, B31 | У них осознанный выбор продукта; у нас `.env` — жёсткая граница, «одобрение не отменяет границы» |
| **`ExecPolicyAmendment`** (одобрение → постоянное правило) | Codex W08 | B31, B44 | Авто-расширение политики из одного клика. Префикс-правила **файлом** — можно, самозапись из рантайма — нет |
| **SQLite `state.db`/sentinel вместо нашего handoff** | Hermes H09 | COPY-CANDIDATES §C | Вторая модель durable-состояния = расходящиеся реализации (B18, B42) |
| **Платформенные адаптеры Hermes** | H11, H12 | COPY-CANDIDATES §C | Свой Telegram-бот. Берём **форму** реестра и specificity, не адаптеры |
| **MCP «всегда наследуется целиком»** | OpenHands W07 | B37 | Расширение поверхности атаки ребёнка без проверки. Берём проверку `tools`, не правило про MCP |
| **Фоновые субагенты без лимита** (+ чужой дефолт 20) | Deep Agents, Claude | A7, A14, B19 | A7 снимается **решением владельца**, чужой дефолт — не наше решение |
| **LLM-уровень детектора петель** | Gemini W05 | B29, A11 | Платный вызов каждые 10 ходов без резерва; двух детерминированных уровней хватает |
| **Второй триггер компакции** | DeepSeek | B22 | У нас уже `context.max_chars`; меняем **форму** (W13), не добавляем порог |
| **Проприетарный код Claude Code** | frontmatter, agent teams | A16 | Лицензия не позволяет; идеи — да |

## Расхождения

| Где | Утверждается | Факт 29.11 | Решение |
|---|---|---|---|
| Задание | reference-копии в `harness/code/rooms/researcher/source/**` | **Каталога нет.** Копии в `jubilant-octo-pancake-main/licensed/hermes/` | Отчёт по реальным путям |
| Задание | модуль `execution_policy.py` | У Hermes он `gateway/hosted_room_execution_policy.py`; у нас свой `harness/execution_policy.py` — **другой модуль** | Три разных «execution policy» — риск при реализации |
| `PROVENANCE.md:5` | «`SHA256SUMS` рядом» | `licensed/hermes/SHA256SUMS` **отсутствует** | Провенанс неполный; либо восстановить из `hermes-reverse` (`VERIFICATION.json`), либо записать, что не хешировано |
| `H-SCAN-HARNESSES.md:22` | «OpenCode: лицензия не подтвердилась (404)» | `raw…/anomalyco/opencode/dev/LICENSE` → **200, MIT** | Снимок не переписываю; для работы OpenCode = MIT, **код копировать можно**. Это открывает W01 |
| `H-SCAN-HARNESSES.md:88` | 404 — «`sst/opencode/main` и `packages/opencode/LICENSE`» | Причина — **переезд** `sst`→`anomalyco`, `main`→`dev`; LICENSE в корне | Впредь брать `default_branch` из API |
| `06 F19` | «аналог `src/hermesrooms/tools.py` без handle» | `session.py:64-68` — **полный** `SubagentHandle`, `:270` HMAC, `:283` проверка | F19 фактически **реализован**, нет интеграции в боевой транспорт |
| `06 F20` | «наш аналог `skills.py` — част.» | Плюс `src/hermesrooms/skills.py:99-275` — **полный** порт | F20 ближе к «есть» |
| `06 F17` | «readiness + `/healthz` — част.» | `collect_readiness` есть, **`/healthz` не вызывает** | «+ healthz» неверно — это и есть работа п.6 топа |
| `06 F23` | «stream.py — **есть**» | 269 строк против 973; `delivered_final_matches`, `_seal_overflow_heads` **отсутствуют** | «Есть» справедливо только для границы sync→async |
| `06 F05` | «Microcompact + маркер… част.» | Точное совпадение: `loop.py:63 CLEARED`, `:294 _compact` | Подтверждено; W13/W14/W16 улучшают форму |
| Claude Code | глубина не указана | Docs 29.11: **3 уровня**, **20** параллельных, `maxTurns`, `permissionMode: plan` | Числа чужие; у нас A7 = без лимита по решению владельца |

## 5 выводов

1. **Hermes как источник кода почти исчерпан: 11 из 13 модулей уже портированы в `src/hermesrooms/`.** Остатки: `record_crash_left_reply`, три-стейт доставки, retention/`result_hash` — все **S**. Главная работа — не «скопировать ещё», а **подключить готовый порт к боевому пути**: `hermesrooms` живёт параллельно `harness/`, и это дублирование опаснее любого недостающего модуля.

2. **Настоящий пробел — не в Hermes, а в модели прав.** `safety.py:119` — циферблат с жёстким полом. OpenCode (`policy.ts:54-71`) решает то, что мы не решили: **`restrict` как монотонный deny, не отменяемый ни `override`, ни «сохранённым одобрением»**. Единственная находка, которая закрывает инженерный пробел и усиливает два наших запрета (B31, B37).

3. **Открытые харнессы дают дешёвые механики, которых нет ни у Hermes, ни у нас.** Три — по одной функции: advisory loop-guard, resolve symlink + перекрытие rm, head+tail усечение. Четвёртая — три-стейт «успех ≠ доставка». Все **S**, все усиливают B40/B30/B22, ни одна не требует решения владельца.

4. **Самое ценное у LangGraph — `interrupt()` — и именно его брать нельзя.** Он **переисполняет узел с начала**; при B30 (запрет слепого повтора) это регресс. Наш `handoff.py:259` строже. То же с `ExecPolicyAmendment` Codex: одобрение → постоянное правило — ровно то, что B31 запрещает.

5. **Документация опережает код в трёх местах и отстаёт в одном.** 06 ставит F19/F20 в «част.», хотя порт полный; F17 в «+ healthz», хотя подключения нет; H-SCAN объявляет MIT OpenCode неподтверждённой, хотя LICENSE отдаёт 200 и репозиторий просто переехал. Первое ведёт к переписыванию готового, второе — к отказу от единственной нужной механики. **Сначала сверить статус порта с кодом, потом решать, что копировать.**

COMPLETION: DONE 6/6
