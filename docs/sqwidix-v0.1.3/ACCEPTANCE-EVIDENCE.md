# Sqwidix v0.1.3 — матрица приёмки

**Статус:** все фазы `V13-P0..P4` выполнены и подтверждены 10.12.2026; незакрытый гейт — `K1` (лучший результат 4/6, причина и условие в [остатке](REMAINING.md)). [Приёмка v0.1.2](../sqwidix-v0.1.2/ACCEPTANCE-EVIDENCE.md)

| Фаза | Требуемое доказательство | Результат |
|---|---|---|
| `V13-P0` | Тег v0.1.2 сверен, наблюдения воспроизведены фикстурами, `summary` проверен на сохранённых кейсах. | **Выполнено 10.12.2026.** Тег: локально и на `origin` объект `668951b461194027d33833e186fd9c07738a920a` → коммит `dad4c6482e40fba20a28765be419570fa1337b75`; ветка `v0.1.3-work` сохраняет базу `ffea7f0`, план `4d5fd96`, уточнённый план `1b9a353`. Фикстуры `harness/tests/fixtures/v012_replies/`: 7 ответов (DSML search_files/write/read, плоский `write` с валидным JSON, плоский `write` с хвостом после объекта, неэкранированные переносы, обрыв `length`), у каждого ожидаемый код и подстрока коррекции в `cases.json`. `parse_action` воспроизвёл 28/28 кодов ошибок протокола сохранённых сессий v0.1.2. `checks/corpus.py summary` проверен на `~/sqwidix-v012/p3.out/{corpus,corpus2,corpus2-retry}`: 13 строк, 0 расхождений с журналом v0.1.2, `unknown=1` × 4, `missing_artifact` × 4, `browser_unavailable` × 2. Происхождение фикстур: исчерпывающий поиск по всем сохранённым сессиям стендов v0.004–v0.1.2 (1 387 `session.jsonl`, 331 кандидат) нашёл три записи `finish_reason=length` — фикстура обрыва заменена точным ответом (21 576 символов, `31a837b`, после тега); ответов с `Invalid control character` не найдено нигде, эта одна фикстура осталась `derived` с записанным происхождением. Итог: 6 точных / 1 derived; тесты `tests/test_v012_replies.py` — 39 passed на ветке. |
| `V13-P1` | Детерминированные коррекции без ослабления протокола; 6/6 финишей канонического корпуса на фиксированных лимитах. | **Выполнено 10.12.2026.** `classify_reply` (`native_call`/`control_chars`/`flat_action`/`other`) и адресные подсказки в `protocol_correction`; в системном сообщении — «проверь одним действием и заверши». Живые диагностические прогоны на `c9caf4c`, `seconds=240`, `steps=8`: `CAN-01` model — `finish`, 2 ошибки, 5 шагов, артефакт ok; `CAN-03` model — `finish`, 2 ошибки, 6 шагов, артефакт ok после браузерной перепроверки. `K2`/`K3` достигнуты; `K1` подтверждается релизным корпусом в P3. Строгость: плоский `write` — ошибка, рассуждения не исполняются, коррекция — шаг (`tests/test_v012_replies.py` — 36 passed, `tests/test_loop.py` зелёный). |
| `V13-P2` | `run_corpus.sh` и `corpus.py summary`; исполняемый рецепт матрицы; Node-требование `REPO-05`. | **Выполнено 10.12.2026.** `checks/run_corpus.sh` (`--profile`, `--scenario`, `--retry-failed`, `--dry-run`, exit 0/1/2; health gate перед каждым прогоном; санкционированный повтор только по `result.json`: `model_error` + `server_error`) и `checks/corpus.py summary`/`health` — в репозитории; контракт покрыт тестами (`tests/test_bench_scripts.py` — 9, `tests/test_corpus_health.py` — 10), живые запуски подтвердили коды 0/1/2. `scripts/run-bench-matrix.sh` (`WORK_DIR --sha SHA [--print-plan]`, снимки `git archive`, `TMPDIR` на диск, apparmor/userns, Node `^22.22.2 \|\| ^24.15.0 \|\| >=26` для REPO-05) — полная матрица 10/10 rc=0 с первого раза на чистом снимке `a0faa6d` (`K6`). |
| `V13-P3` | Фактический режим сетевой изоляции `REPO-04`; корпус, smoke и сравнение приняты; ревью проведено. | **Выполнено 10–11.12.2026.** `REPO-04` (`K7`): `sudo unshare -n`, inode раннера `4026531833` ≠ inode сценария ⇒ `namespace=true`, `ENETUNREACH`, `limitations=[]`, 7/7, exit 0. `REPO-02` rc=0 (steps=8), `REPO-03` rc=0 (12/12), `REPO-05` rc=0 (Node 24.22.3), `REPO-06` rc=0, `SMOKE-MINI` rc=0. Матрица `a0faa6d` — 10/10 с первого раза. Корпус: семь попыток; **`K1` достигнут в попытке 7** (`21480ae`, 6/6 финишей, 0 повторов, 96–238 с при `seconds=240`) — средствами стриминга (`stream = true`) и `max_output_tokens = 32768` на согласованном маршруте. `K3` достигнут (5–7 шагов). `K2` в попытке 7 не выполнен (3/3/1/2/1/3); лучший — попытка 5. Артефакт `CAN-02` — `patrol_static` в обоих профилях. Подробности — [журнал](BENCHMARK-RESULTS.md), открытые гейты — [остаток](REMAINING.md). |
| `V13-P4` | Обновление и откат, четыре локальных guard, три зелёных workflow и независимая проверка Draft Release. | **Выполнено 10.12.2026.** Версии `0.1.3` в девяти файлах (`d3fc99d`), changelog и руководство по фактическим возможностям. Апгрейд v0.1.2→v0.1.3: профиль и ключ `0600` сохранены, checkpoint 0.1.2 возобновлён 0.1.3, артефакт не изменён; откат на копии данных — 0.1.2 открывает профиль и возобновляет checkpoint 0.1.3 (`scripts/check-upgrade-rollback.py`, exit 0). Матрица на `a0faa6d` — 10/10 rc=0 с первого раза. Четыре локальных guard чисты на `d39cca2`. `acceptance.yml` (run 48595676932, 5/5 job) и `nightly.yml` с реально прошедшим live-job (run 48595676874) зелёные на `d39cca2`. Тег `v0.1.3` (`2cf27a5` → `d39cca2`), `release-desktop.yml` (run 48597333013) зелёный; Draft Release скачан и независимо проверен: 18 вложений, `14/14 OK`, `Verified OK`. Публикация не выполнялась. |

## KPI → доказательство

| KPI | Цель | Фаза | Доказательство |
|---|---|---|---|
| `K1` | 6/6 финишей | P1, P3 | **Достигнут** в попытке 7 (`21480ae`): `summary` — 6 строк, все `finish`, 0 повторов |
| `K2` | ≤ 2 ошибки протокола | P1, P3 | В попытке 7 — 3/3/1/2/1/3 (**не достигнут**); лучший — попытка 5, все ≤ 2 |
| `K3` | ≤ 8 шагов | P1, P3 | Попытка 7 — 7/6/5/5/5/6, все ≤ 8 |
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

## Ревью v0.1.3

Таблица «область → доказательство». Полный набор harness на стенде (`c9caf4c`): 2511 passed, 6 skipped (Playwright до установки, установленный wheel, Rust supervisor); backend-набор и matrix — ниже.

| Область | Доказательство |
|---|---|
| Первый старт | Живой `doctor --offline --test-generation --json`: `model` — маршрут `/models` доступен, `model.id` — `model_listed`, `model.generation` — финальный текст получен (10.12.2026, `c9caf4c`). `corpus.py health` — `ok`/`model_listed`, HTTP 200. Тесты: `test_cli_diagnostics_p1_5.py`, `test_cli_non_interactive.py`, `test_corpus_health.py` (10, включая 401/500/таймаут/битый профиль). Апгрейд v0.1.2→v0.1.3: `doctor` на поднятом профиле видит Model ID. |
| Протокол | `test_loop.py` — коды ошибок, «плоская форма только для finish», действия из рассуждений не исполняются, коррекция — шаг; `test_v012_replies.py` — 36 тестов на 7 фикстурах (код `parse_action`, класс `classify_reply`, подстрока коррекции). Живые диагностические прогоны: 2 ошибки протокола и 5/6 шагов на `c9caf4c`. |
| Разрешения | `test_approval_mode.py` (6), `test_permissions_matrix.py`, `test_ask_user_contract.py`, `test_ask_user_queue.py`: подтверждения, `permission_required`/`secret_required` как штатные остановки кода 1. |
| Бюджет | `test_budget_pre.py` (57), `test_cycle_budget_fuse.py`, `test_cycle_deadline.py`, `test_budget_pre_http.py`; живой предел `seconds = 240` сработал в попытке 1 корпуса (`stop_reason=seconds_exhausted`) — бюджет не обходится. |
| Отмена | `test_cooperative_cancel.py`, `test_global_stop.py`, `test_stop_interrupt.py`, `test_stop_no_child_leak.py`: отмена ожидания и остановка без утечки детей. |
| Desktop | `test_desktop_bridge_protocol.py` (39), `test_desktop_workspace.py` (13), `harness-app` — `bridge-parity`, `electron-tauri-parity`, `ipc-contract`, RU/EN и клавиатура в E2E; нативные Electron 3/3 и полный Tauri — в стендовой матрице. |
| Совместимость | `scripts/check-upgrade-rollback.py` на стенде: v0.1.2 → v0.1.3 (профиль и ключ `0600` сохранены, checkpoint 0.1.2 возобновлён 0.1.3, артефакт не изменён) и откат на копии данных (0.1.2 открывает профиль и возобновляет checkpoint 0.1.3); `test_resume.py` — старый checkpoint; wheel и оба имени CLI — `scripts/test-installed-wheel.sh`; Linux x64/arm64 — вложения черновика. |
| Матрица и CI | `scripts/run-bench-matrix.sh` на финальном SHA — `matrix/state`; `acceptance.yml` (включая `browser_artifacts` без пропуска), `nightly.yml` с реальным live-job, `release-desktop.yml` — ссылки на прогоны записаны в разделе ниже. |

## CI на финальном SHA

| Workflow | Прогон | SHA | Результат |
|---|---|---|---|
| `acceptance.yml` | [48772567026](https://github.com/drakezakuru/harness/actions/runs/48772567026) | `407af1c` | success, 5/5 job. Первый запуск упал только в `server-and-pg` на шаге установки пакетов: `apt-get update` — `packages.microsoft.com` 403 в образе раннера; перезапуск failed-job прошёл |
| `nightly.yml` | [48772566943](https://github.com/drakezakuru/harness/actions/runs/48772566943) | `407af1c` | success; job `live` — `1 passed, 2 deselected in 22.27s`, `utc=2026-12-11T11:23:55Z base_url=https://api.zakapi.tech/v1 model=opencode/deepseek-v4.1-flash-1017 status=0`, артефакт `sqwidix-live-evidence` скачан и проверен |
| `acceptance.yml` | [48586694666](https://github.com/drakezakuru/harness/actions/runs/48586694666) | `a0faa6d` | success, 5/5 job: `docs-and-guards`, `core-and-wheels`, `server-and-pg`, `desktop-renderer`, `desktop-native` |
| `nightly.yml` | [48586694765](https://github.com/drakezakuru/harness/actions/runs/48586694765) | `a0faa6d` | success; job `live` — `1 passed, 2 deselected in 19.16s`, `utc=2026-12-10T15:58:38Z base_url=https://api.zakapi.tech/v1 model=opencode/deepseek-v4.1-flash-1017 status=0` (артефакт `sqwidix-live-evidence`); job `http-502` — `1 passed`, `http=502 stop_reason=model_error partial=true requests=1` |
| `nightly.yml` (live) | [48586195765](https://github.com/drakezakuru/harness/actions/runs/48586195765) | `f8f5804` | success, live-job прошёл |
| `acceptance.yml` | [48581418827](https://github.com/drakezakuru/harness/actions/runs/48581418827) | `65ef4b3` | success, 5/5 job |

`desktop-native` на `a0faa6d` зелёный — это те же Electron- и Tauri-тесты, что падали на стенде по окружению (`DISPLAY`, `tauri-driver`), то есть падение было стендовым, не кодовым. `core-and-wheels` исполняет `browser_artifacts` без skip (`K8`).

## Проверка Draft Release v0.1.3

Независимая проверка в 17:09 UTC 10.12.2026 в отдельном каталоге `~/.cache/sqwidix-v013-draft.ydwPu7/`, журнал — `verification.log` рядом со скачанными файлами. Локальный `dpkg-deb` отсутствует, control-поля DEB извлечены эквивалентно через `ar` + `tar`.

- Черновик: `gh release view v0.1.3` вернул `isDraft=true`, `tagName=v0.1.3`, имя `Sqwidix v0.1.3`, 18 вложений. Имена и размеры всех 18 файлов совпали с метаданными GitHub (`diff` списков пуст). **Замечание по процедуре:** первый `gh release download` был оборван таймаутом оболочки, четыре DEB скачались усечёнными (4 `FAILED` в `sha256sum`); повторное скачивание только этих четырёх файлов дало точные размеры GitHub, после чего проверка прошла полностью. Это ограничение инструмента, не дефект релиза, — важно, что усечение было замечено контрольными суммами, а не принято на веру.
- Тег: аннотированный `2cf27a541ec3f488f53c9c406232061757218056` → коммит `d39cca28327af3f8eb41755e500bc2d934ce5172`; `git ls-remote origin 'refs/tags/v0.1.3*'` дал те же значения. `release-desktop.yml` run [48597333013](https://github.com/drakezakuru/harness/actions/runs/48597333013) на `d39cca2` — success (build-linux x64/arm64, sign, publish-release).
- Контрольные суммы: `LC_ALL=C sha256sum --check --strict SHA256SUMS` — **14/14 OK**, код 0. Покрытые 14: 4 DEB, 2 AppImage, 2 `run.sh`, 6 SPDX.
- Подпись: `cosign verify-blob` v2.6.1 — **`Verified OK`** с identity `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.3` и issuer `https://token.actions.githubusercontent.com`.
- Версии и архитектуры: `sqwidix` 0.1.3 arm64/amd64 (Tauri DEB), `sqwidix-desktop` 0.1.3 arm64/amd64 (Electron DEB); AppStream внутри обоих Tauri DEB — `<release version="0.1.3"`; AppImage — ELF x86-64 и ARM aarch64; оба `run.sh` прошли `bash -n`.
- Документы: скачанные `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` побайтово совпали с файлами из тега (`cmp`). [Draft Release v0.1.3](https://github.com/drakezakuru/harness/releases/tag/v0.1.3)

### Перетег на финальный SHA `6fc5a45` (11.12.2026)

Первый черновик и тег сняты: `gh release delete v0.1.3 --yes`, удалён remote и local тег `2cf27a5` → `d39cca2`. Новый аннотированный тег `dbd2e9d44c8cae3435006defd51a8d3535eec0fd` → коммит `6fc5a45724cb07249002a5fbaa13e3ba61ea19d2`; `git ls-remote origin 'refs/tags/v0.1.3*'` подтвердил оба значения. `release-desktop.yml` run [48797984753](https://github.com/drakezakuru/harness/actions/runs/48797984753) на `6fc5a45` — success после одного перезапуска `sign`: первый запуск упал на шаге `cosign-installer` из-за глобального 502 у `rekor.sigstore.dev` (проверено с двух машин), не из-за кода.

Независимая проверка скачанного черновика (11.12.2026, `~/.cache/sqwidix-v013-draft2/`):

- **18 вложений**, `isDraft=true`, `tagName=v0.1.3`, имя `Sqwidix v0.1.3` — совпадает с ожиданием.
- `LC_ALL=C sha256sum --check --strict SHA256SUMS` — **14/14 OK**, код 0 (4 DEB, 2 AppImage, 2 `run.sh`, 6 SPDX).
- `cosign verify-blob --bundle SHA256SUMS.sigstore.json` с identity `.../release-desktop.yml@refs/tags/v0.1.3` и issuer `token.actions.githubusercontent.com` — **`Verified OK`**.
- Версии и архитектуры: Tauri DEB `sqwidix` 0.1.3 amd64/arm64, Electron DEB `sqwidix-desktop` 0.1.3 amd64/arm64; AppImage — ELF x86-64 и ARM aarch64; оба `run.sh` — `bash -n` ok.
- Документы в черновике побайтово совпали с файлами тега (`cmp`).

**Публикация не выполнялась** — черновик оставлен как есть по условию задания (публикация требует отдельного подтверждения владельца).

## Запись доказательства

Каждая запись содержит UTC, точный SHA, команду или workflow/job, ожидаемый и фактический исход, ссылку на лог или артефакт. Записи о CLI-остановках и производительности дублируются в [отчёте корпуса](BENCHMARK-RESULTS.md). Блокер идёт в [остаток](REMAINING.md) с условием закрытия. Финальный evidence-коммит — после тега, с `[skip ci]`; тег остаётся на проверенном SHA.
