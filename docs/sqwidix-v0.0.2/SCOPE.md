# Sqwidix v0.0.2 — SCOPE и единая шкала фаз

**Статус:** документ-источник истины по объёму. Код не менялся, тесты не запускались. Все статусы ниже — **план/наличие кода**, а не результат прогона. Слова `NOT RUN` и `OPEN` означают, что доказательств выполнения нет.

**Зачем этот файл.** До него `README/PLAN/DECISIONS` держали `ask_user`, `stage`, `stop(interrupt)` в «v2», а `CLIENT-UX/CLIENT-ARCH` и `core/ENGINE-PLAN.md` требовали их в v0.0.2. Это один decision record: **все решения владельца остаются в v0.0.2**. Поздняя работа называется **«v0.0.2, поздняя фаза»**, а не «v2». Ни одна работа не удалена и не отправлена в v2.

## 1. Шкала фаз v0.0.2 (порядок исполнения: **CLI-first**)

| Фаза | Имя | Что закрывает | Gate |
|---|---|---|---|
| 0 | Docs / contract | Терминология, scope, решения, протокол, лицензии | документы согласованы; `go` владельца |
| 1 | **CLI Safety (Python)** | `snapshot`, `atomic-write`, 3-way `rollback`, `permissions` (`B1`/`B2`), `network-gate` (`N5`), `secret-paths`/`vcs-config-deny`/`TurnCheckpointStore` (`N1`/`N2`/`N7`), `checkpoint-basic` | **live writes в CLI разрешены только после этой фазы**; см. `SECURITY-BLOCKERS.md` |
| 2 | Engine foundations | cycle token/ledger, steer queue, stop-child foundation (graceful stop + per-child cancel без interrupt), `max_turns` mapping (`Limits.steps`), role registry all call sites (2/2.5) | engine-тесты; старые сценарии не сломаны; write-hook и полный `stop(interrupt)` — фаза 6 |
| 2.5 | Local roles | `roles/local/*.md`, registry, 6+4 промптов, права, known-bug | роль реально попадает в prompt; read-only не пишет |
| 3a | **CLI цикл + Sidecar (Python)** | терминальный цикл (`Plan-before-Edit`, `VerificationRunner`, `ToolPassport`, `ReadTracker`, `edit-actions`, `budget fuse`), JSONL sidecar (`harness sidecar --json`) и `PROTOCOL.md` contract test | CLI работает end-to-end на fake-модели/реально после safety gate; corpus зелёный |
| 3b | **Desktop host security + bridge** | Electron/Tauri `SEC-07` foundation (`B3`/`B4`/`B7`/`N3`/`N4`/`N6`: `init-bridge`, `withGlobalTauri:false`, `contract-rules.json`), `cycle.*` bridge, grants, preload/E2E | renderer не запускает процесс; grant enforced; **обязателен перед реальными циклами в GUI** |
| 0.5 | Client fake-core (UI test track) | Офлайн UI-контур и тесты (вкл. fake `question`/`stage`/`interrupt`/global stop) — исполняется после 3a (или параллельно по запросу), не блокирует CLI 1–3a | UI-состояния и jsdom/Playwright тесты зелёные без модели/сети/записи |
| 4 | Real engine UI + reviewer | GUI Sqwidix сразу поверх рабочего `harness sidecar` (`3a`+`3b`), независимый ревьюер | итог не зелёный без ревью; stop честный |
| 5 | Lifecycle | close/before-quit, resume, deadline, один цикл на проект | закрытие = checkpoint, не «пауза» |
| 6 | **v0.0.2, поздняя фаза (CLI → GUI)** | `ask_user`, `stage`, per-write checkpoint, `stop(interrupt)`, глобальный `Стоп`, третий арбитр, идеи субагентами, серверный режим, typed findings, board/narrator (только при потребителе) | каждая работа имеет тест и честный статус |
| 7 | Acceptance / release | Полный прогон, evidence, license-notices, feature flags | все инварианты подтверждены или явно `NOT RUN` |

Phase 6 — не «v2» и не «после релиза»: это поздняя часть того же v0.0.2. Внутренний порядок engine-работ A–G задаёт `core/ENGINE-PLAN.md §0` (F → C → E → D → B → A → G) и он не отменяется этой таблицей.

Это **единственная phase matrix**. `README.md`, `DESIGN.md`, `PLAN.md`, `core/ACCEPTANCE-PLAN.md` и `core/IMPLEMENTATION-BACKLOG.md` ссылаются на неё и не вводят собственных номеров фаз; расхождение = дефект документа (work item `DOC-01`).

## 2. Feature → phase → status → source of truth

Статусы: `decision` — решение владельца записано; `code-absent` — в текущем коде нет; `planned` — работа в плане; `OPEN` — блокер; `NOT RUN` — тесты не запускались. Ни одна строка не означает «реализовано». Канонический тест-файл для каждого пункта и статус `NOT RUN` — `PLAN.md §Test manifest`; матрица инвариантов — `PLAN.md §Traceability matrix`.

| Feature / инвариант | Фаза | Статус | Source of truth | Примечание |
|---|---|---|---|---|
| Документы, терминология, scope | 0 | decision / docs | этот файл; `DECISIONS.md §2` | текущая работа |
| Полный клиент на fake-core | 0.5 | planned / code-absent | `client/CLIENT-UX.md`; `PLAN.md` фаза 0.5 | чат сейчас на `setTimeout`; threads/pins/drafts в `useState` |
| Settings: 10 разделов incl Data | 0.5 | planned / code-absent | `client/CLIENT-UX.md §10`; `PLAN.md` 0.5; `DESIGN.md §8` | General, Appearance, Model, Subagents, Skills, Commands, Hooks, MCP, Usage, Data; `Ctrl+,`; deep-link `settings.<section>`; default General |
| `ask_user` + `question` + `waiting_user` + `answer` | 0.5 UI fake; 6 engine | decision / planned / code-absent | `DECISIONS.md §3`; `FUNCTIONAL.md §3.1`; `core/ENGINE-PLAN.md §3`; `PROTOCOL.md §7` | не вырезать; root-only и синхронный в v0.0.2, без branch-scheduler |
| `stage` как объект + `stage.started/finished` | 0.5 UI fake; 6 engine | decision / planned / code-absent | `DECISIONS.md §3`; `FUNCTIONAL.md §8`; `core/ENGINE-PLAN.md §4`; `PROTOCOL.md §8` | stage — группировка, не checkpoint и не права; wire `done` → UI `passed`; `total:null` → без `/M` |
| `stop(interrupt)` + `aborted` + `effect` | 0.5 UI fake; 6 engine | decision / planned / code-absent | `DECISIONS.md §3`; `core/ENGINE-PLAN.md §6`; `PROTOCOL.md §6.3` | graceful — раньше; interrupt — поздняя фаза |
| Глобальный межпапочный `Стоп` / `Стоп всех` | 0.5 UI fake; 6 engine | decision / planned / code-absent | `DECISIONS.md §3`; `FUNCTIONAL.md §13`; `PLAN.md` | не «v2»; UI-рейл и межпапочный реестр циклов |
| Третий арбитр | 6 | decision / planned / code-absent | `DECISIONS.md §3`; `SUBAGENTS.md §3` | после двух разногласий; read-only |
| Идеи субагентами | 6 | decision / planned / code-absent | `DECISIONS.md §3`; `FUNCTIONAL.md §9` | только в «до стопа»; read-only агенты |
| Серверный режим (opt-in) | 6 | decision / planned / code-absent | `DECISIONS.md §3`; `FUNCTIONAL.md §14` | не по умолчанию; отдельное подтверждение |
| Per-write checkpoint / write journal | 6 | decision / planned / code-absent | `DECISIONS.md §3`; `core/ENGINE-PLAN.md §7` | требует `atomic-write` |
| Snapshot + manifest | 1 | planned / code-absent | `FUNCTIONAL.md §5`; `PLAN.md` фаза 1 | `TurnCheckpointStore` не снимок цикла |
| Atomic write (temp+fsync+rename, hashes) | 1 | planned / code-absent | `FUNCTIONAL.md §5`; `PLAN.md` `atomic-write` | сейчас `write_text` |
| Conflict-safe rollback | 1 | planned / code-absent | `FUNCTIONAL.md §5` | 3-way, base/result hash |
| `read_only\|ask\|full` mapping, default `ask`, `never` недоступен | 1 | planned / code-absent | `FUNCTIONAL.md §6`; `PROTOCOL.md §9`; `SECURITY-BLOCKERS.md §1` | wire-enum, UI-label `read-only`; `Local` — не режим; `READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}`; отключает `write`/`spawn`/сеть и MCP (до `D29`); `engine_approval` выводится детерминированно из `permission` |
| Network-gate | 1 | planned / code-absent | `FUNCTIONAL.md §6`; `PLAN.md` | сейчас web в `READ_ONLY_ACTIONS` |
| Checkpoint-basic (cadence 10 + close) | 1/5 | partial code | `session.py:92-100`; `FUNCTIONAL.md §10` | атомарная запись есть (доработать `O_EXCL`+`fsync(dir)`); graceful close foundation — фаза 1, полный UX — фаза 5 |
| Cycle token + at-least-once ledger | 2 | planned / code-absent | `core/ENGINE-PLAN.md §8` | нет `cycle.py`; `run/resume` токен не вызывает; для `read_only` файлы цикла вне `workspace` (`<session.dir>/cycles/<folder_token>/<cycle_id>/`) |
| Steer на безопасной границе | 2/3 | partial code | `loop.py:472-506`; `core/ENGINE-PLAN.md §5` | серверный `SteerTransport`; локального канала нет |
| `max_turns` → `Limits.steps` | 2 | OPEN / code-absent | `SUBAGENTS.md §2`; `core/ENGINE-PLAN.md` | в Python нет `max_turns`; в фазе 2 маппится аргумент `max_turns`→`Limits.steps`, в 2.5 подключается из `roles/local/*.md` |
| Role registry во всех call sites | 2/2.5 | OPEN / code-absent | `ARCHITECTURE.md §6`; `SUBAGENTS.md §8` | `children.py:15`, `loop.py:190,258,438,813,838,847,929`, `server_children.py:113,126-151`, `server_runtime.py:41`, `cli.py:176,701,1225`, `offline_worker.py:73,246` (`parity_client.py:95` — мёртвый список, не runtime call site) |
| Локальные роли `roles/local/*.md` (+10) | 2.5 | planned / code-absent | `SUBAGENTS.md §8`; `PLAN.md` 2.5 | серверный manifest не трогать |
| Sidecar JSONL + `cycle.*` bridge | 3 | planned / code-absent | `ARCHITECTURE.md §3/§12`; `PLAN.md` 3; `PROTOCOL.md` | единый долгоживущий `harness sidecar` под host-супервизором (без `commands.jsonl` spool); `bridge-contract.json` 34 ops, `cycle.*` (вкл. `cycle.diff`/`rollback*`) нет |
| Reviewer (отдельный контекст) | 4 | planned / code-absent | `FUNCTIONAL.md §8`; `PLAN.md` 4 | `review.py` — человеческие слоты |
| Close/resume/deadline | 5 | planned / code-absent | `FUNCTIONAL.md §10/§4`; `PLAN.md` 5 | Electron `app.quit()` без `before-quit` (единый budget 5000 мс + kill `-pgid`) |
| Typed findings | 6 | planned / code-absent | `SUBAGENTS.md §7` | сейчас строка в `finish.report` |
| Board/narrator | 6, только при потребителе | decision / planned / code-absent | `DECISIONS.md §3`; `SUBAGENTS.md §10` | не выдавать за v0.0.2 UI |
| License-notices / rights / quarantine | 7 | OPEN | `DECISIONS.md §5`; `SECURITY-BLOCKERS.md §3`; `core/ACCEPTANCE-PLAN.md §4` | см. таблицу лицензий |
| Tauri host parity | 1/3 | OPEN | `SECURITY-BLOCKERS.md §1 B7`; `ARCHITECTURE.md §12` | общий `bridge-contract.json` уже есть; фаза 1 foundation (`contract-rules.json`, `init-bridge`, `withGlobalTauri:false`, close-foundation, license), фаза 3 `cycle.*` parity |
| Persistence клиента (threads/pins/drafts) | 0.5 | OPEN / code-absent | `client/CLIENT-UX.md` C-UX-012; `PLAN.md` 0.5 | `useState` + `setTimeout(1300)`; reload теряет всё |
| Пресеты запуска (`custom\|bugfix\|refactor\|audit\|migration`) | 0.5 UI fake; 4 real UI | planned / code-absent | `DESIGN.md §3`; `FUNCTIONAL.md §2, §6.2, §7`; `PLAN.md` 0.5/4 | предзаполняют роль/скилл/политику без старта и без повышения прав (монотонность); реальные роли зависят от 2.5 (`D27(b)`) |
| `Plan-before-Edit` (`plan_before_edit`, `waiting_plan`) | 0.5 UI fake; 3–4 core | planned / code-absent | `FUNCTIONAL.md §5, §8`; `DESIGN.md §3, §5`; `PLAN.md` 0.5/3/4 | в 1..5 core без `6 late` `stage`/`ask_user`; `READ_ONLY_TOOLS` на предплане; снимок после `plan.approve`; требует расширения `PROTOCOL.md` (`plan.ready`/`plan.approve`/`waiting_plan`) до фазы 3 |
| Verification Loop + `VerificationRunner` + repeated-failure guard | 0.5 fake UI; 3/4 core; 6 late (`interrupt`) | planned / code-absent | `FUNCTIONAL.md §8, §11`; `DESIGN.md §5, §6`; `core/ENGINE-PLAN.md §6.3`; `PLAN.md` 3/4 | trust-gate `sha256` allowlist, `shell=False`+`env_clear()`, компактный `evidence[]`/`not_checked[]`, исходы `real_fail\|timeout\|infra\|flaky`, отсечение 2 одинаковых отказов; базовый runner в ф.3 (`SID-10`), интеграция с `reviewer` в ф.4 (`REV-01`); в Phase-1 gate не входит |
| Очередь follow-up задач | 0.5 UI fake; 5 lifecycle | planned / code-absent | `DESIGN.md §3, §6`; `FUNCTIONAL.md §2, §3`; `PLAN.md` 0.5/5 | до 10 задач на `(folder_token, thread_id)`, свёрнутый баннер после `completed`, заморозка при сбое/стопе; в `0.5` session-only (при `D27(a)=demo`) без раздувания gate 0.5, durable в фазе 5 |
| Бюджет токенов/стоимости (`soft warning` + `budget fuse`) | 0.5 UI fake; 3–5 core | planned / code-absent | `FUNCTIONAL.md §4`; `DESIGN.md §3, §6`; `PLAN.md` 3/5 | учёт root+дети+reviewer перед каждым model call; 80% `budget.warning`, 100% `budget_exceeded`; требует `limits.update`/`budget.warning`/`usage` в `PROTOCOL.md` и закрытия `D8`/`D11`/`D30` |
| `ToolPassport` + барьерный планировщик + `ReadTracker` + каскад редактирования | 1..5 core (ф.1 `atomic-write`/сырые `sha256`; ф.2.5/3 планировщик/edit-actions); 6 late (`WriteHook`) | planned / code-absent | `ARCHITECTURE.md §13`; `core/ENGINE-PLAN.md §2.5.1, §7.2–§7.4`; `FUNCTIONAL.md §5` | параллельный пул `readOnly && concurrentSafe`, барьер перед `write`/`patch`/`spawn`, `(agent_id, context_epoch, rel_path)` с raw-bytes `sha256`, `SEARCH/REPLACE` / `unified_diff` / controlled `fuzzy_matched` |
| `SKILL.md` progressive disclosure | 0.5 UI fake; 2.5/3–4 core (ф.1 только `dir_fd`/`secret_paths`) | planned / code-absent | `FUNCTIONAL.md §7`; `ARCHITECTURE.md §6, §13`; `DESIGN.md §8` | индекс `name+description` (`~20k`), `skill_view` в `READ_ONLY_TOOLS`, trust `sha256`; удалённый `skills.search` выключен; сама фича не блокирует Phase-1 safety gate |
| Hooks контур (12 событий, `sha256`, exit `2`) | 1 (`B1` fail-closed); 2 (per-`agent_id` lock); 5 (`LIF-06` 12 событий) | OPEN / code-absent | `FUNCTIONAL.md §6.1`; `ARCHITECTURE.md §13`; `core/SECURITY-FIX-DESIGN.md §3.B1` | `shell=False`, `env_clear()`, `killpg(-pgid)`, `5000 ms` close-budget, повторная валидация `updated_input`; HTTP-хуки — `D28` |
| Проектные Slash-команды (`.harness/commands/*.md`) | 0.5 UI fake; 3–4 core | planned / code-absent | `FUNCTIONAL.md §2`; `DESIGN.md §3, §8` | без inline-shell, однопроходная подстановка в preview + `<untrusted_content>`, `max_permission`, `run_in: task` без SSH/`task.run` |
| Безопасный MCP-контур (`stdio`/`http`) | 0.5 UI fake; 3–4 core (ф.1 только `N5`/`redact()`) | planned / code-absent | `FUNCTIONAL.md §6.2`; `ARCHITECTURE.md §13`; `SECURITY-BLOCKERS.md §1 B4/N5` | default-deny allowlist, `env_clear()`, `pgid`, `http`/`Test connection` через `N5`, запрет в `read_only`/`waiting_plan` до `D29`; не блокирует Phase-1 gate |
| Quote-Verified Project Memory (`facts.json` + `Settings → Data`) | 0.5 UI fake; 2.5/3 core (ф.1 только `secret_paths`/N2/`redact()`) | planned / code-absent | `FUNCTIONAL.md §12`; `ARCHITECTURE.md §6, §13`; `DESIGN.md §8` | `ActionSpec` (запрет в `read_only`), замороженный снимок на ход, `stale` при правке файла; дефолт авто-записи — `D31` |
| `route_roles`, дедуп `findings` & Known-bug Eval Benchmark | 0.5 UI fake; 2.5/4 core; 7 (`live_eval`) | planned / code-absent | `SUBAGENTS.md §4–§7, §9–§10`; `core/SUBAGENT-PLAN.md §6–§7, §12` | детерминированный `route_roles` (`6+4`, `cap <= 4`, публичный `brief`), склейка `findings` + safe `steer` без текста находки, `N=3` benchmark |
| Клиентские расширения цикла (W10): Hunk-comments, Rewind Timeline, `Turn Process Folding`, `Ctrl+K`, `Usage & Cost` | 0.5 UI fake; 1..5 core (ф.3–5, Timeline 2 точки); 6 late (`target_write_seq`, `stop_all`) | planned / code-absent | `client/CLIENT-UX.md §3–§9, §15`; `client/CLIENT-ARCH.md §5.2, §9.4, §11.3`; `DESIGN.md §5–§8` | безопасный `STEER_HEADER` без сырого diff-кода, 3-way `Safe/Unsafe/Ignored`, единый `Ctrl+K`, `Fake ·` и `n/a` cache hit rate |
| Устойчивость провайдера (Failover, Backoff+Jitter, Circuit Breaker, emergency `keep-5`) | 3–5 core; 6 late (`ask_user`) | planned / code-absent | `FUNCTIONAL.md §11`; `core/ENGINE-PLAN.md §2.5.2`; `PROTOCOL.md §5, §6.2` | per-sidecar circuit breaker, non-sticky fallback без `0.0`-ловушки, `model_error` → `state:"error"` |
| `diagnostics.bundle`, `cycle.export`, мультипроектный rail и офлайн-деградация | 0.5 UI fake; 1 (`SAF-08` `redaction-rules.json`); 3–5 core; 4 (`cycle.export` после `D4`); 6 late (глобальный `↻ N`) | planned / code-absent | `FUNCTIONAL.md §6.2, §11–§13`; `SECURITY-BLOCKERS.md §1 B3/B4/N5`; `core/ENGINE-PLAN.md §8.1, §9` | host-only `diagnostics.bundle` (`0600`), `cycle.status({})` + `onEvent` (без `cycle.listActive`), `EngineBadge` (`Fake core` \| `Local engine`) vs `Network: denied` |

## 3. Что считается «сделано»

Только одновременно:

1. Код в репозитории и тест в каноническом файле из `PLAN.md §Test manifest`.
2. Тест **запущен** на зафиксированном коммите; приложен лог/evidence.
3. Нет регрессии старых сценариев (JEV, server steer, handoff, SQLiteSession, server children).
4. Документ обновлён без формулировок «это уже есть».
5. Для UI — jsdom + Chromium (или manual Tauri/Electron для оконного поведения); jsdom не доказательство визуала.

Отсутствие любого пункта = `NOT RUN`, не «готово».

## 4. Границы, которые не меняются

- Работа в живой папке; не подменная копия. Единый файл блокировки `active.lock` per-`folder_token` (без `unlink`) хранится в `<session.dir>/cycles/<folder_token>/active.lock`; в режиме `read_only` все служебные файлы цикла (`token.json`, `events.jsonl`, `manifest.json`) также выносятся за пределы `workspace` (в `<session.dir>/cycles/<folder_token>/<cycle_id>/`), чтобы проектная папка оставалась строго неизменной.
- Один активный цикл на проект; разные папки — можно. Глобальный реестр активных циклов для межпапочного `Стоп` хранится в `<session.dir>/active-cycles.json` (с постоянным `active-cycles.lock` + `atomic_write`, не в проектной папке и без второго реестра `<appData>/cycles.json`).
- Checkpoint продолжения — только `Session.write_checkpoint` (`session.py:92`), `<session.dir>/<session>/checkpoint.json`; второго `checkpoint.json` в `.harness/cycles/<cycle_id>/` нет.
- Renderer не запускает процесс и не строит argv/env; единственный spawn — main (`runner.ts`; для sidecar — новый host-модуль).
- Права только сужаются; `read_only` — жёсткий пол; `never` не выставляется из UI.
- Серверный режим — только явный выбор, не по умолчанию.
- Лицензии: `harness` MIT + NOTICE; `harness-app` AGPL-3.0-or-later, но файла LICENSE нет; `backend` AGPL, файла LICENSE нет; 38 серверных ролей — права не подтверждены, только reference/quarantine; `roles/local` писать заново; hoplite — только clean-room.

## 5. Закрытые решения владельца (`D1–D31`, 2026-12-01)

См. `DECISIONS.md §6` и `core/IMPLEMENTATION-BACKLOG.md §12` — **все `D1–D31` закрыты** (`RESOLVED 2026-12-01`), открытых вопросов перед `go` нет:
- **Фаза 0.5:** in-app + background OS уведомления (`D5`), глобальный `Стоп` `↻ N` в header/рейле + `Ctrl+K` (`D9`), starter-роли только через `Duplicate` (`D20`), durable store для threads/pins/drafts/follow-up + default роль `implementer` + кнопки этапа только в `0.5 fake` до фазы 6 (`D27`).
- **Фаза 1:** строгие исключения снимка без секретов, лимит `512 MiB` / `5000` файлов (ENOSPC fail-closed), retention `5` циклов или `7` дней (`D1–D3`); вся сеть default-deny с 4-scope (`D14`), `allow_project` в app-data TTL `7` дней (`D22`); серверный `allow_write` запрещён до фазы 6 (`D25`); Tauri `SEC-07` foundation в фазе 1 + `cycle.*` parity в фазе 3 (`D26`).
- **Фазы 2–7:** `cycle.export` `markdown|json` (`D4`), duplex stdio sidecar (`D6`), серверный режим строго opt-in без `.env`/ключей (`D7`), `soft_warning_pct = 80%` + учёт стоимости ревьюера/арбитра (`D8`, `D11`), rename кода после фазы 7 (`D10`), `cycle_active` блок с переходом/стопом (`D12`), отдельный `roles/local/manifest.json` + MIT (`D13`, `D21`), `stop.deferred` > `effect:unknown` (`D15`), `stage_start/finish` (`D16`), per-child Stop в фазе 6 (`D17`), `max_turns` cap 16 / implementer 12 / arbiter 8 (`D18`), `AGENTS.md` 16 KiB с усечением (`D19`), `board/narrator` `NOT STARTED` до потребителя (`D23`), flags `opt-in` после acceptance (`D24`), HTTP-хуки запрещены (`D28`), MCP запрещён в `read_only`/`waiting_plan`/read-only субагентах (`D29`), при `Not tracked` в `until_stop` fallback `100` шагов / `60` мин (`D30`), `Project Memory` авто-запись `OFF` + cap `200` (`D31`). Ни одно решение не отменяет §2.
