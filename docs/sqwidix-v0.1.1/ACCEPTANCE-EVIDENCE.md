# Sqwidix v0.1.1 — критерии приёмки и доказательства

**На 9 декабря 2026 года приёмка v0.1.1 завершена, Draft Release проверен.** Исходный общий SHA `v0.1.0-work` и `v0.1.1-work` совпал с планом — `8f1f069156c4b814ab2db36ce2ee03598f94425f`. Тег `v0.1.0` (`779f676ca306194a681b748b5f6ea4c6ae9754ec`) проверен по вложениям черновика и влит через `658561cc4946655d1fff5e41b22ce052e2677820` с сохранением старых коммитов ветки. [Draft Release v0.1.0](https://github.com/drakezakuru/harness/releases/tag/untagged-0ad7c9b0057a2fce600b)

| Фаза | Критерий приёмки | Статус доказательства |
|---|---|---|
| `V11-P0` | Отдельные результаты endpoint, Model ID и генерации. Подтверждённый 429 отличается от временного rate limit. Отмена, fallback и строгий бюджет проверены на фикстурах. | `e81c84a`, 38 тестов на стенде, `~/sqwidix-v011/p0.T0VjFR/p0-test.log`. |
| `V11-P1` | Запуск без оператора выдаёт артефакт либо объяснимый stop reason. Обычный интерактивный путь работает. Финальное действие, строгий разбор полей, пустой ответ и checkpoint покрыты. | `9b364f8`, 78 тестов на стенде с P0, CLI, loop и sidecar, `~/sqwidix-v011/p1.VQnD4Y`. |
| `V11-P2` | Реальные Electron/Tauri показывают согласованные статусы, отказ, отмену, fallback и события субагента. Проверены RU/EN, клавиатура, фокус и восстановление. | `dbdd909`, typecheck и 11 точечных тестов. `766ba4a`, обе нативные оболочки прошли на стенде и в CI. |
| `V11-P3` | Полная матрица CAN и REPO, smoke делегирования, сравнение CLI с указанными маршрутами. Каждый артефакт проверен по своему критерию. | `CAN-01..03` прошли в headless-вариантах обоих профилей. `REPO-02..06` и живое делегирование прошли. Исходные остановки и результаты Hermes сохранены. [Отчёт бенчмарков](BENCHMARK-RESULTS.md) |
| `V11-P4` | Linux x64/arm64, все три workflow успешны, live-job выполнен, файлы скачанного черновика соответствуют манифесту и подписи тега. | Пройдено на `e0654c5`. У скачанного черновика 18 вложений, контрольные суммы `14/14 OK`, подпись `Verified OK`. [Draft Release v0.1.1](https://github.com/drakezakuru/harness/releases/tag/untagged-6ac76201e477552fbdcc) |

## Матрица на стенде и в CI

| Где | Что должно пройти |
|---|---|
| Локально | Проверка Markdown, сканирование секретов, инвентарь старых имён с тестами, актуальность сгенерированных путей. |
| `amazon-kokoleka` | Ядро, self-install, wheel, server dependencies, backend, PostgreSQL roundtrip, typecheck, Vitest, Chromium E2E, Rust, нативные Electron/Tauri, корпус. |
| `acceptance.yml` | Docs/guards, core/wheels, server/Pg, desktop-renderer и desktop-native. |
| `nightly.yml` | Детерминированный HTTP 502 и фактически успешный live-eval. Пропущенный live-job остаётся открытой проверкой. |
| `release-desktop.yml` | Пакеты x64/arm64, подпись, манифест, Draft Release с ожидаемым SHA и тегом. На вложениях черновика при текущем составе — 14/14 `OK` и `cosign verify-blob: Verified OK`. |

## Запись доказательства

Для каждой проверки указать дату UTC, commit SHA, workflow/job или команду, ожидаемый и фактический результат, ссылку на лог либо артефакт. Для Draft Release записать URL черновика, тег, тип загрузки файлов и проверенную identity. [Инструкция проверки](USER-GUIDE.md)

Последние успешные проверки v0.1.0 остаются доказательствами базовой линии. [Приёмка v0.1.0](../sqwidix-v0.1.0/ACCEPTANCE-EVIDENCE.md)

## Журнал кандидатов

- 09.12.2026, `dbdd90920e8ed9b08c24e56975c9ffa91c560ca4`. Nightly прошёл HTTP 502 и живой role eval (`1 passed, 2 deselected in 36.33s`). В acceptance прошли guards, desktop-renderer и server/Pg. Self-install ожидал старое поведение пустого каталога, нативный Electron получил checkpoint и упал на регистре строки проверки. Фикстуры приведены к контракту в `766ba4a`. [Nightly](https://github.com/drakezakuru/harness/actions/runs/48331485117) · [Live-job](https://github.com/drakezakuru/harness/actions/runs/48331485117/job/148400903273) · [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48331484765)
- 09.12.2026, `766ba4a9d288b8d8df85ec43a756fc36f32c0ec5`. Локальные guards прошли (Markdown, 0 несогласованных находок сканера секретов, инвентарь старых имён с четырьмя тестами, сгенерированные пути). Acceptance и Nightly прошли, включая обе нативные оболочки и живую оценку за 24,66 с. [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48333122604) · [Nightly](https://github.com/drakezakuru/harness/actions/runs/48333122586)
- 09.12.2026, `766ba4a`, `~/sqwidix-v011/matrix.lmGN1a/matrix/`. На стенде прошли wheel, server dependencies, backend, PostgreSQL roundtrip, typecheck, Vitest, Chromium (71), Cargo check/test/build и нативные Electron (3) и Tauri. Стендовый тест единственного определения live-маршрута обнаружил копии исходников для сборки wheel и Desktop внутри снимка. При повторе копии вынесены в отдельные каталоги рядом со снимком.
- 09.12.2026, `519c0c85868fb992257a19fb87756e06e9ec8a20`, `~/sqwidix-v011/upgrade.2Ojbrq/upgrade.log`. Из установленного wheel v0.1.0 создан прерванный сеанс с выполненной записью. Установка v0.1.1 поверх v0.1.0 прочитала прежний профиль, `sessions list` и `sessions show` нашли сеанс, `sessions resume` завершил его по checkpoint. Файл создан ровно один раз, прежние профиль и ключ остались доступны. На раздельных снимках стенда прошли ядро (2450), self-install и Rust profile supervisor (36), установленный wheel (5). Все пять jobs acceptance прошли. Живой role eval прошёл за 17,84 с. [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48334135454) · [Live-job](https://github.com/drakezakuru/harness/actions/runs/48334135307/job/148410348274)
- 09.12.2026, `d13a194706161774e88194a7479b894315b9d994`. На стенде прошли 13 тестов CLI после ревью финального JSON. Тесты подтвердили сохранение буквального `<think>` в параметрах и отклонение склеенного JSON, `NaN` и `Infinity`. Лог `~/sqwidix-v011/protocol-review.Xgm6J1/review.log`.
- 09.12.2026, 15:31–15:37 UTC, `befceb2a59b6554ea8c38da49aa53dd4f1811054`, `~/sqwidix-v011/release-matrix.dfW0mA/source/matrix/`. На чистых раздельных снимках прошли ядро (2453), self-install и Rust profile supervisor (36), установленный wheel (5), server dependencies (58), backend (745), PostgreSQL roundtrip, typecheck, Vitest (419), Chromium (71), Cargo check/test/build (27), нативный Electron (3) и Tauri. Валидация AppStream прошла. Все строки итоговой матрицы в `state` завершились с `rc=0`.

## Проверка Draft Release v0.1.1

- Аннотированный тег `v0.1.1` (`0e52d4a571dbd00632f6c1a39aef61e876f8e884`) локально и на `origin` указывает на `e0654c5b2521ad809b2654ed240db964b0b7fae1`. Отличия от стендовой матрицы `befceb2` находятся в `docs/sqwidix-v0.1.1/`. На теговом SHA прошли четыре локальных guard и `git diff --check`.
- На `e0654c5` прошли пять jobs `acceptance.yml` и два jobs `nightly.yml`. Live-job на согласованном ZakAPI завершился с `status=0`, `1 passed, 2 deselected in 18.05s`. Проверка HTTP 502 подтвердила `stop_reason=model_error`, `partial=true` и ровно один запрос. [Acceptance](https://github.com/drakezakuru/harness/actions/runs/48341618604) · [Nightly](https://github.com/drakezakuru/harness/actions/runs/48341617930) · [Live-job](https://github.com/drakezakuru/harness/actions/runs/48341617930/job/148437324395) · [HTTP 502](https://github.com/drakezakuru/harness/actions/runs/48341617930/job/148437323404)
- `release-desktop.yml` прошёл по push тега `v0.1.1` на `e0654c5`. Обе нативные сборки выполнили проверки установки и удаления `.deb`, затем прошли `sign` и создание черновика. [Release Desktop](https://github.com/drakezakuru/harness/actions/runs/48342943281)
- 09.12.2026, 21:30 UTC. GitHub вернул `isDraft=true` и `tagName=v0.1.1`. Через `gh release download` скачаны 18 вложений, их размеры совпали с метаданными GitHub. `sha256sum --check --strict SHA256SUMS` дал `14/14 OK`. Имена в манифесте совпали с 14 вложениями, которые он покрывает. `cosign verify-blob` v2.6.1 дал `Verified OK` с identity `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.1` и issuer `https://token.actions.githubusercontent.com`. Все четыре `.deb` имеют версию `0.1.1` и ожидаемую архитектуру `amd64` или `arm64`. В обоих Tauri `.deb` AppStream указывает `0.1.1`. ELF обоих AppImage подтвердил x86-64 и AArch64, оба run-скрипта прошли `bash -n`. Вложения `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` побайтово совпали с файлами из тега. Локальный журнал проверки `~/.cache/sqwidix-v011-draft.5pRQfF/verification.log`. [Draft Release v0.1.1](https://github.com/drakezakuru/harness/releases/tag/untagged-6ac76201e477552fbdcc)

## Ревью

| Область | Что проверено |
|---|---|
| Первый запуск | Self-install локального профиля и удалённого worker проверяется через два настоящих CLI-входа с фикстурами SSH, systemd и модели. В `doctor` отдельно видны каталог, точный ID и явно запрошенная генерация. |
| Надёжность | HTTP 401/403, 404, временный 429, подтверждённая квота, 502/503, таймаут и неопределённый расход покрыты тестами. Истечение общих дедлайнов ограничивает повторы, отмена останавливает ожидание. Fallback выполняется через уже согласованный маршрут. |
| Протокол и безопасность | Действия разбираются только из финального текста. Дубликаты ключей, лишние поля и недопустимые JSON-константы отклоняются. Префикс размышлений отбрасывается с сохранением буквального текста в параметрах. Плоский `finish` совместим. Режим без оператора сохраняет разрешения и заканчивает работу с отдельной причиной для согласования, секрета и ответа владельца. |
| Desktop | Нативные проверки проходят с настоящим sidecar. Общий интерфейс проверен на RU/EN, Tab, видимый фокус, доступные имена и размеры целей. События fallback, остановки, чекпоинта и дочерних агентов используют существующий Desktop IPC. |
| Совместимость | CLI установился поверх v0.1.0 и возобновил сохранённую сессию. Electron и Tauri выполняют существующие сценарии открытия старых профилей и каталогов сессий. |
| Релиз | Python package и CLI, Electron, Tauri, Rust package и lockfile, AppStream сверены с версией 0.1.1. В руководстве есть команды проверки подписанного манифеста, диагностики и продолжения с checkpoint. Тег, подпись и скачанные вложения черновика проверены. |
