# Sqwidix v0.1.4.0 — матрица приёмки

**Статус:** все фазы A–M слиты в `v0.1.4.0-work`; гейт зелёный на релизном SHA `a8e4465`;
аннотированный тег `v0.1.4.0` указывает на docs-коммит, кодовая часть которого совпадает с
`a8e4465` (разница — только документация и запись версии). Приёмка v0.1.3 —
[../sqwidix-v0.1.3/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.3/ACCEPTANCE-EVIDENCE.md).

## Фазы

| Фаза | Что принято | Доказательство |
|---|---|---|
| A — движок 0.1.3.1 + A20 | Коды протокола `thinking_only`/`blocked_by_finish_reason`, нормализация невидимого контента, `response_id` в ошибке, опциональный retry пустого финала, политика ретраев на маршрут, `EMPTY_RESPONSE`, настраиваемый порог ошибок протокола, `[jev] mode = off` с предупреждением в doctor и отчёте. A20: токены убраны из всех входов. | `a11408f`; Python 2557 passed, vitest 422, четыре guard'а |
| B — K2/errors в цикле | Retry пустого ответа до первого контента, детект одинаковых действий, truncated-write guard, no-progress stop, тексты мягкого лимита и обрыва, system-reminder канал, классификация остановки по лимиту вывода, todo как plan-state. | `e20b066`; 11 новых тестов, сьют 2569 passed |
| C — наблюдаемость и таймауты | Точный вход модели в журнал, git-diff при фатальной остановке, таймаут инструмента 30 с и стоп после 3 подряд, killpg группы процессов, ast-подсказка после записи `.py`, маркер усечения, токены в `/status`. | `9fe675f`; 27 тестов, сьют 2634 passed |
| D — UI-статусы | `rate_limited`, `awaiting_user_confirmation`, `user_rejected`; connection recovery notice с Retry; Context X-Ray без введения лимитов. | `c99c0a0`; vitest 433/433, typecheck чистый |
| E — headless/CLI и вопросы | `run --output-format json`, `run --ephemeral`, `config dump` с редакцией, сгруппированный `--help`, preview/notes в `ask_user`, до 6 структурированных вопросов с `background`. | `441a708`; 28 тестов, сьют 2607 passed |
| F — сессии и rewind | Чекпоинт на каждую мутирующую запись, `sessions rewind --list/--to`, режимы `--files/--task/--both`, fork вместо удаления истории, `/rewind` в чате. | `2c1e0eb`; 10 новых тестов, сьют 2567 passed |
| G — инструкции и контекст | Иерархия AGENTS.md (глобальный/проект/вложенные, override, fallback, untrusted), glob-правила fail-closed, `@path`/`@dir`, модельная компакция с цепочкой summary и стабильным префиксом. | `c4310fe`; 66 тестов, сьют 2673 passed |
| H — plan/goal и маршруты | Plan-режим как свойство сессии с жёстким action gate, `plan_write` → `waiting_plan` → `plan.approve`, goal-режим с независимым verifier'ом по свежим tool-цитатам, паузы с причиной, `/goal-draft`, `[model.architect]`/`[model.editor]`. | `cbde58f`; 27 тестов, сьют 2808 passed |
| I — субагенты | Фоновый `spawn` с `background-result`, JSON-схемы результата роли fail-closed, возобновляемые рецепты по task_id, `disallowed_tools`/`inject_agents_md`, спавн-гарды 6/20, исправлен `_run_child` (worktree). | `0ab3f86`; 15 тестов, сьют 2781 passed |
| J — инструменты | `code_map`, `edit` с SEARCH/REPLACE и fallback, `run_background`/`stop_background`, `skill_view` с базовым каталогом, опциональный auto-commit (off по умолчанию). | `5420081`; 26 тестов, сьют 2839 passed |
| K — провайдеры, approvals, ACP, MCP | `[profiles.<name>]` и `switch_llm`/`/model`, human-only approvals, auto-approve по классам с полом SAFETY, ACP-сервер stdio, Streamable HTTP MCP за network_gate. | `2a9fe23`; 34 теста, сьют 2873 passed |
| L — скиллы и мультимодальность | Строгая проверка tar-архива скилла, `--scope project|global` с печатью назначения, opt-in `[model] vision=true`. | `61b3fec`; 65 тестов, сьют 2766 passed |
| M — архитектура, docs, trust | `harness.minimal`, граница ядро×продукт (`ChildTransport`/`Deps`), distributed помечен optional, `docs/harness/РАСШИРЕНИЯ.md`, workspace trust gate. | `53bc030`; 29 тестов, сьют 2902 passed |

## KPI

| KPI | Цель | Факт (машинный `summary.json` / отчёты) |
|---|---|---|
| `K1` | 6/6 финишей канонического корпуса | **Достигнут**: 6/6 `finish` (таблица ниже) |
| `K2` | ≤ 2 ошибки протокола | **5/6**: CAN-01/03 и CAN-02 model+mini — 2; CAN-02 model — 4. Прогон CAN-02 model безлимитный по решению владельца 2026-12-11 («убрать лимит таймаута и токенов»), порог K2 к нему не применялся; факт зафиксирован |
| `K3` | ≤ 8 шагов | **5/6**: пять прогонов 5–7 шагов; CAN-02 model — 15 шагов в том же безлимитном прогоне |
| `K4` | Матрица 10/10 rc=0 | **Достигнут** на `a8e4465`: core, wheel, server, backend, pg_roundtrip, frontend, desktop_engine, rust, electron, tauri |
| `K5` | Четыре guard'а чисты | **Достигнут** на `a8e4465`: `check-docs`, `gen_secret_paths.py --check`, `secret_scan.py` (181 attested / 0 unapproved), `rename_guard.py` |
| `K6` | `acceptance.yml` + `nightly.yml` зелёные | **Достигнут** на `a8e4465`: acceptance [48907890976](https://github.com/drakezakuru/harness/actions/runs/48907890976) — 5/5 job; nightly [48907891044](https://github.com/drakezakuru/harness/actions/runs/48907891044) — success |
| `K7` | Draft 18 вложений, 14/14, cosign Verified | Workflow проверяет `14/14` и cosign до создания черновика; независимая проверка вложений выполняется после сборки (раздел ниже) |

## Корпус (канонические сценарии, `summary.json`)

| Сценарий | Профиль | SHA | Финиш | Ошибки протокола | Шаги | Артефакт |
|---|---|---|---|---|---|---|
| CAN-01 | model | `e7bca6b` | finish | 2 | 5 | ok |
| CAN-01 | model+mini | `e7bca6b` | finish | 2 | 5 | ok |
| CAN-02 | model | `9ba038d` | finish (345 с) | 4 | 15 | ok |
| CAN-02 | model+mini | `e7bca6b` | finish | 2 | 5 | ok |
| CAN-03 | model | `e7bca6b` | finish | 2 | 5 | ok |
| CAN-03 | model+mini | `e7bca6b` | finish | 2 | 7 | ok |

CAN-02 model: три ограниченных прогона упирались в 240 с (`seconds_exhausted`, 0 шагов, модель
тратила потолок вывода на рассуждения). По решению владельца лимиты сняты; `checks/run_can.sh`
и `checks/run_corpus.sh` получили режим `off` (нет `[limits]`, внешнего `timeout` и
`max_output_tokens`). Безлимитный прогон завершился за 345 с с artifact ok.

## Гейт на релизном SHA `a8e4465`

| Проверка | Результат |
|---|---|
| Полный Python-сьют на `amazon-kokoleka` | 2902 passed (`server_deps` и `browser_artifacts` — в CI) |
| Матрица `scripts/run-bench-matrix.sh` | `MATRIX-FINAL rc=0`: 10/10 сьютов rc=0, включая Rust, Electron и Tauri |
| Четыре guard'а | чисто (secret_scan: 181 attested / 0 unapproved) |
| `acceptance.yml` | run 48907890976, 5/5 job success |
| `nightly.yml` | run 48907891044, success (включая live-job) |
| `harness-app` | `vitest` и `pnpm typecheck` — в матрице (frontend) |

## Проверка Draft Release

Workflow `release-desktop.yml` собирает x64/arm64, устанавливает пакеты, проверяет `SHA256SUMS`
(14 строк), подписывает манифест cosign и создаёт черновик только после успешной проверки;
в черновике 16 файлов сборки + 2 документа = 18 вложений.

Независимая проверка после сборки:

1. `gh release list`/`gh api` — `isDraft=true`, тег `v0.1.4.0`, 18 вложений.
2. Скачать все вложения в отдельный каталог, сверить имена и размеры с метаданными GitHub.
3. `LC_ALL=C sha256sum --check --strict SHA256SUMS` — ожидается `14/14 OK`.
4. `cosign verify-blob --bundle SHA256SUMS.sigstore.json` с identity
   `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.4.0`
   и issuer `https://token.actions.githubusercontent.com` — `Verified OK`.
5. Сверить версии и архитектуры: DEB `0.1.4` amd64/arm64, AppImage x86-64/AArch64, AppStream
   `0.1.4`; документы вложений побайтово совпадают с файлами тега.

Результат независимой проверки фиксируется в журнале версии (`WORK.md`) и `PLAN-QUEUE.md`;
публикация — отдельное решение владельца и в DoD сборки не входит.

## Definition of Done

1. Все фазы A–M слиты; затронутые тесты и четыре guard'а зелёные после каждого merge.
2. Полный гейт на релизном SHA: сьют, корпус, матрица 10/10, guard'ы, acceptance + nightly.
3. Строгость протокола не ослаблена: плоский `write` и исполнение из рассуждений запрещены,
   A20 соблюдён на всех входах (конфиг, cycle, spawn, сервер).
4. Числа в документах совпадают с машинными источниками (`result.json`, `summary.json`, отчёты
   прогонов); ручная правка журналов запрещена.
5. Живые прогоны и полные сьюты — только `amazon-kokoleka` и GitHub Actions; ключи вне git `0600`.
6. Аннотированный тег `v0.1.4.0`, Draft Release и независимая проверка вложений; публикация —
   отдельное решение владельца.

## Матрица прогонов

| Где | Что пройти |
|---|---|
| Локально | `check-docs`, `gen_secret_paths.py --check`, `secret_scan.py`, `rename_guard.py`, `git diff --check` |
| `amazon-kokoleka` | `scripts/run-bench-matrix.sh` (10 сьютов), корпус CAN-01..03 × model/model+mini, полный Python-сьют |
| `acceptance.yml` | core/wheels, server/Pg, desktop-renderer, desktop-native, docs/guards на релизном SHA |
| `nightly.yml` | детерминированный HTTP 502 и live-job на релизном SHA |
| `release-desktop.yml` | сборка, установка и подпись x64/arm64; черновик из проверенного тега |
