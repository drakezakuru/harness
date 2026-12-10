# Sqwidix v0.1.3 — матрица приёмки

**Статус:** база v0.1.2 зафиксирована; доказательства v0.1.3 ожидаются. [Приёмка v0.1.2](../sqwidix-v0.1.2/ACCEPTANCE-EVIDENCE.md)

| Фаза | Требуемое доказательство | Результат |
|---|---|---|
| `V13-P0` | Тег v0.1.2 сверен, наблюдения воспроизведены фикстурами, `summary` проверен на сохранённых кейсах. | **Выполнено 10.12.2026.** Тег: локально и на `origin` объект `668951b461194027d33833e186fd9c07738a920a` → коммит `dad4c6482e40fba20a28765be419570fa1337b75`; ветка `v0.1.3-work` сохраняет базу `ffea7f0`, план `4d5fd96`, уточнённый план `1b9a353`. Фикстуры `harness/tests/fixtures/v012_replies/`: 7 ответов (DSML search_files/write/read, плоский `write` с валидным JSON, плоский `write` с хвостом после объекта, неэкранированные переносы, обрыв `length`), у каждого ожидаемый код и подстрока коррекции в `cases.json`. `parse_action` воспроизвёл 28/28 кодов ошибок протокола сохранённых сессий v0.1.2; тесты `tests/test_v012_replies.py` — 19 passed. `checks/corpus.py summary` проверен на `~/sqwidix-v012/p3.out/{corpus,corpus2,corpus2-retry}`: 13 строк, 0 расхождений с журналом v0.1.2, `unknown=1` × 4, `missing_artifact` × 4, `browser_unavailable` × 2. Два фикстуры помечены `derived`: в сохранённых 107 ответах v0.1.2 нет ни одного отказа `Invalid control character` и ни одного `finish_reason=length`. |
| `V13-P1` | Детерминированные коррекции без ослабления протокола; 6/6 финишей канонического корпуса на фиксированных лимитах. | **Выполнено 10.12.2026.** `classify_reply` (`native_call`/`control_chars`/`flat_action`/`other`) и адресные подсказки в `protocol_correction`; в системном сообщении — «проверь одним действием и заверши». Живые диагностические прогоны на `c9caf4c`, `seconds=240`, `steps=8`: `CAN-01` model — `finish`, 2 ошибки, 5 шагов, артефакт ok; `CAN-03` model — `finish`, 2 ошибки, 6 шагов, артефакт ok после браузерной перепроверки. `K2`/`K3` достигнуты; `K1` подтверждается релизным корпусом в P3. Строгость: плоский `write` — ошибка, рассуждения не исполняются, коррекция — шаг (`tests/test_v012_replies.py` — 36 passed, `tests/test_loop.py` зелёный). |
| `V13-P2` | `run_corpus.sh` и `corpus.py summary`; исполняемый рецепт матрицы; Node-требование `REPO-05`. | Ожидается |
| `V13-P3` | Фактический режим сетевой изоляции `REPO-04`; корпус, smoke и сравнение приняты; ревью проведено. | Ожидается |
| `V13-P4` | Обновление и откат, четыре локальных guard, три зелёных workflow и независимая проверка Draft Release. | Ожидается |

## KPI → доказательство

| KPI | Цель | Фаза | Доказательство |
|---|---|---|---|
| `K1` | 6/6 финишей | P1, P3 | `run_corpus.sh` + `summary` в журнале |
| `K2` | ≤ 2 ошибки протокола | P1, P3 | `protocol_errors` в `result.json` |
| `K3` | ≤ 8 шагов | P1, P3 | `spend.steps` |
| `K4` | `summary` = 13 строк v0.1.2 | P0 | `summary` на сохранённых кейсах |
| `K5` | `run_corpus.sh` контракт | P2 | `--dry-run` тест, exit codes |
| `K6` | матрица 10/10 с первого раза | P2, P4 | `matrix/state` |
| `K7` | namespace `REPO-04` | P3 | `repo04-*.json`, сравнение `netns_inode` |
| `K8` | `browser_artifacts` без skip | P4 | лог acceptance |
| `K9` | черновик 18/14/14/Verified | P4 | `verification.log` |

## Definition of Done

1. Все KPI `K1..K9` закрыты; недостигнутый KPI — в [REMAINING](REMAINING.md) с причиной и условием закрытия, лимиты не менялись.
2. Ни один тест строгости протокола не удалён и не ослаблен; плоский `write` и исполнение из рассуждений по-прежнему запрещены.
3. Все прогоны записаны в [журнал](BENCHMARK-RESULTS.md); цифры журнала совпадают с `summary` (K4-принцип: ручная правка запрещена).
4. Матрица и живые прогоны исполнены только на `amazon-kokoleka`/GitHub Actions; ключи вне git `0600`.
5. Draft Release скачан и проверен независимо; evidence-коммит `[skip ci]` после тега; публикация — отдельное решение владельца.

## Матрица прогонов

| Где | Что пройти |
|---|---|
| Локально | `check-docs`, `secret_scan.py`, `rename_guard.py` + тест, `gen_secret_paths.py --check`, `git diff --check`. |
| `amazon-kokoleka` | `scripts/run-bench-matrix.sh`: core, wheel, server deps, backend, PostgreSQL, typecheck, Vitest, Chromium (включая `browser_artifacts`), Cargo, нативные Electron/Tauri; корпус одной командой; апгрейд v0.1.2→v0.1.3 и откат. |
| `acceptance.yml` | Core/wheels, server/Pg, desktop-renderer, desktop-native, docs/guards на релизном SHA; браузерные артефактные проверки без пропуска. |
| `nightly.yml` | Детерминированный HTTP 502 и реально прошедший live-job на релизном SHA. |
| `release-desktop.yml` | Сборки и установка x64/arm64, подписанный манифест, черновик из проверенного тега. |

## Проверка Draft Release

1. Сверить локальный и удалённый тег `v0.1.3^{}` с финальным SHA и SHA workflow. Подтвердить `isDraft=true` и имя тега.
2. Скачать все вложения `gh release download v0.1.3` в отдельный каталог. Сопоставить с метаданными GitHub: ожидается 18 вложений, имена и размеры совпадают.
3. `LC_ALL=C sha256sum --check --strict SHA256SUMS` — ожидается `14/14 OK`.
4. `cosign verify-blob --bundle SHA256SUMS.sigstore.json` с identity `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.3` и issuer `https://token.actions.githubusercontent.com` — требуется `Verified OK`.
5. Сверить версии и архитектуры четырёх DEB (`0.1.3`, amd64/arm64), AppStream `0.1.3`, архитектуры AppImage (x86-64/AArch64), `run.sh` (`bash -n`) и побайтовое совпадение вложенных документов с тегом. Записать ссылку на черновик, UTC проверки и журнал (`verification.log`).

## Запись доказательства

Каждая запись содержит UTC, точный SHA, команду или workflow/job, ожидаемый и фактический исход, ссылку на лог или артефакт. Записи о CLI-остановках и производительности дублируются в [отчёте корпуса](BENCHMARK-RESULTS.md). Блокер идёт в [остаток](REMAINING.md) с условием закрытия. Финальный evidence-коммит — после тега, с `[skip ci]`; тег остаётся на проверенном SHA.
