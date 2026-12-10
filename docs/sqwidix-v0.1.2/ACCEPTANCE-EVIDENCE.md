# Sqwidix v0.1.2 — матрица приёмки

**Статус:** все фазы `V12-P0..P4` закрыты 10.12.2026; Draft Release `v0.1.2` собран, скачан и независимо проверен. Публикация ожидает отдельного подтверждения владельца. [Базовая приёмка](../sqwidix-v0.1.1/ACCEPTANCE-EVIDENCE.md)

| Фаза | Требуемое доказательство | Результат |
|---|---|---|
| `V12-P0` | Базовый SHA, неизменённые канонические промпты, положительные и отрицательные проверки артефактов. | `v0.1.1^{}` = `e0654c5b2521ad809b2654ed240db964b0b7fae1`, ветка содержит план `97de2aa`. Промпты/флаги/лимиты — `checks/corpus/can-corpus.json`, исходные и исторические строки — [отчёт](BENCHMARK-RESULTS.md). `checks/corpus.py selftest --browser` на стенде три раза дал 11/11 ожидаемых исходов (SVG, факел, патруль, часы), `pytest tests/test_corpus_checks.py` локально — `5 passed, 1 skipped`. |
| `V12-P1` | Фикстуры финального ответа, коррекции, плоского `finish`, разрешений, дедлайна, отмены и строгого бюджета. | `harness/tests/test_loop.py` — коды `empty_final` / `invalid_json` / `invalid_schema` / `duplicate_field` / `unknown_action`, короткая коррекция через штатный шаг, плоский `finish` в системном сообщении, поддельное действие в рассуждении не исполняется и получает коррекцию с указанием лимита вывода. `test_model_diagnostics.py` — `max_output_tokens` из профиля уходит в запрос и валидируется конфигом. Живые диагностические прогоны исходных `CAN-01..03` без подсказки оператора прошли на стенде; финальный корпус — в `V12-P3`. [Отчёт](BENCHMARK-RESULTS.md) |
| `V12-P2` | Сбой после записи, неизвестный исход, повторное возобновление, старый checkpoint. Нативные Electron/Tauri с паритетом, RU/EN и клавиатурой. | `tests/test_recovery_p2.py` (6 тестов): остановка до действия с чистым workspace, подтверждённая запись ровно один раз после resume, повторный resume завершённой сессии отклонён, конкурентный resume даёт `HandoffBusy` («сессия уже выполняется другим запуском», CLI-код `session_busy`), checkpoint реальной v0.1.1 сессии (fixture `v011_session/`) возобновляется текущим кодом. Неизвестный исход: `stop.deferred` (`effect=unknown`, `test_stop_interrupt`) и баннер `unknown-effect-banner` в StatusCard с причиной, шагом и RU/EN (15 UI-тестов, typecheck). Нативные оболочки на стенде с текущим кодом: Electron 3/3 и Tauri (checkpoint, resume, отмена, fallback, дочерние события, переподключение). [Отчёт](BENCHMARK-RESULTS.md) |
| `V12-P3` | CAN в двух профилях, REPO, smoke и журнал ревью; полная стендовая матрица — в `V12-P4` на финальном SHA. | Выполнено 10.12.2026 UTC. Явная проверка генерации (`harness doctor`: маршрут, Model ID, финальный текст) — ok. Корпус `CAN-01..03` в двух профилях, две полные попытки (`a40e344`, `668cbba`) и один диагностический повтор — все записи, включая внешние `HTTP 524` и валидные артефакты при неуспешном CLI, в [журнале](BENCHMARK-RESULTS.md); четыре сценария прошли штатным `finish` на релизном кандидате `668cbba`, открытый гейт — внешний 524 на `CAN-02` mini с условием закрытия. `REPO-02..06` и `SMOKE-MINI` — rc=0 на `668cbba`; `REPO-04`: фактически проверенная изоляция — запрет Python-сокета, network namespace недоступен, `network_disabled=false`, timeout и memory enforced. Hermes — исторические результаты v0.1.1, Gemini — исключён по решению владельца. Ревью первого старта, протокола, разрешений, бюджета, отмены, Desktop и совместимости — в [журнале](BENCHMARK-RESULTS.md). |
| `V12-P4` | Обновление и проверка отката, четыре локальных guard, три зелёных workflow и повторная проверка вложений Draft Release. | Версии `0.1.2` во всех пакетах (pyproject, `__version__`, package.json, Cargo.toml/lock, tauri.conf.json, AppStream) — коммит `8a4c7ce`; changelog и руководство обновлены. Апгрейд v0.1.1→0.1.2: приватный профиль и ключ `0600` сохранились, старая сессия (checkpoint v0.1.1) возобновлена, артефакт не изменился — exit 0. Откат на копии данных: 0.1.1 открывает скопированный профиль и возобновляет checkpoint, записанный 0.1.2 — exit 0 (`~/sqwidix-v012/upgrade/upgrade.log`). Матрица на `dad4c64`: 10/10 сьютов rc=0, включая нативные Electron 3/3 и Tauri ([журнал](BENCHMARK-RESULTS.md)). Четыре локальных guard — чисто. `acceptance.yml` (run 48559259022, 5/5 job) и `nightly.yml` с реальным live-job (run 48559258998) зелёные на `dad4c64`. Аннотированный тег `v0.1.2` (`668951b` → `dad4c64`); `release-desktop.yml` — run 48560738308. Draft Release независимо проверен: 18 вложений, `14/14 OK`, `cosign verify-blob: Verified OK` (identity workflow `refs/tags/v0.1.2`), версии и архитектуры сверены — записи в разделе ниже. |

## Матрица прогонов

| Где | Что пройти |
|---|---|
| Локально | Проверка Markdown, сканирование секретов, проверка старых имён с тестами, актуальность сгенерированных путей. |
| `amazon-kokoleka` | Core, self-install, wheel, серверные зависимости, backend, PostgreSQL roundtrip, typecheck, Vitest, Chromium, Cargo check/test/build, нативные Electron/Tauri, корпус и обновление с v0.1.1. |
| `acceptance.yml` | Core/wheels, server/Pg, desktop-renderer, desktop-native, docs/guards на релизном SHA. |
| `nightly.yml` | Детерминированный HTTP 502 и реально прошедший live-job на релизном SHA. |
| `release-desktop.yml` | Сборки и установка x64/arm64, подписанный манифест, черновик из проверенного тега. |

## Проверка Draft Release

1. Сверить локальный и удалённый тег `v0.1.2^{}` с финальным SHA и SHA workflow. Подтвердить `isDraft=true` и имя тега.
2. Скачать все вложения командой `gh release download v0.1.2` в отдельный каталог. Сопоставить их с метаданными GitHub и списком подписанного манифеста.
3. Запустить `sha256sum --check --strict SHA256SUMS`. Для текущего состава ожидаются 18 вложений и `14/14 OK`. Записать фактический состав, а при расхождении выяснить причину перед закрытием гейта.
4. Выполнить `cosign verify-blob` для `SHA256SUMS` с `SHA256SUMS.sigstore.json`, identity `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.2` и issuer `https://token.actions.githubusercontent.com`. Требуется `Verified OK`.
5. Сверить версии и архитектуры четырёх DEB, версию AppStream, архитектуры AppImage и вложенные документы с тегом. Записать ссылку на черновик, UTC проверки и независимый журнал.

## Проверка Draft Release v0.1.2

Независимая проверка в 14:11 UTC 10.12.2026 в отдельном каталоге `~/.cache/sqwidix-v012-draft.UKtGIt/`, журнал — `verification.log` рядом со скачанными файлами. Локальный `dpkg-deb` отсутствует, control-поля DEB извлечены эквивалентно через `ar` + `tar`.

- Черновик: `gh release view v0.1.2` вернул `isDraft=true`, `tagName=v0.1.2`, 18 вложений. Имена и размеры всех 18 файлов совпали с метаданными GitHub (`diff` списков пуст).
- Тег: аннотированный `668951b461194027d33833e186fd9c07738a920a` → коммит `dad4c6482e40fba20a28765be419570fa1337b75`; `git ls-remote origin 'refs/tags/v0.1.2*'` дал те же значения. `release-desktop.yml` run [48560738308](https://github.com/drakezakuru/harness/actions/runs/48560738308) на `dad4c64` — success (build-linux x64/arm64, sign, publish-release).
- Контрольные суммы: `LC_ALL=C sha256sum --check --strict SHA256SUMS` — **14/14 OK**, код 0. Покрытые 14: 4 DEB, 2 AppImage, 2 `run.sh`, 6 SPDX.
- Подпись: `cosign verify-blob` v2.6.1 — **`Verified OK`** с identity `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.2` и issuer `https://token.actions.githubusercontent.com`.
- Версии и архитектуры: `sqwidix` 0.1.2 arm64/amd64 (Tauri DEB), `sqwidix-desktop` 0.1.2 arm64/amd64 (Electron DEB); AppStream внутри обоих Tauri DEB — `<release version="0.1.2" date="2026-12-10"/>`; AppImage — ELF x86-64 и AArch64; оба `run.sh` прошли `bash -n`.
- Документы: скачанные `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` побайтово совпали с файлами из тега (`cmp`). [Draft Release v0.1.2](https://github.com/drakezakuru/harness/releases/tag/v0.1.2)

## Запись доказательства

Каждая запись содержит UTC, точный SHA, команду или workflow/job, ожидаемый и фактический исход, ссылку на лог или артефакт. Записи о производительности и CLI-остановках также идут в [отчёт корпуса](BENCHMARK-RESULTS.md). Обнаруженный блокер идёт в [остаток](REMAINING.md) с условием закрытия.
