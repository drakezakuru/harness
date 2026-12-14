# Sqwidix v0.1.4.4: матрица приёмки

Внутренняя версия: `0.1.15`. Финальный гейт-SHA кода: `3a0b695a7e223ca3356292c25adb8b775fd8df04`. Обе волны слиты последовательно в `v0.1.4.0-work`.

## Объём выпуска

В [решениях](./decisions.json) 22 пункта, включая 7 P0 и 8 P1 из [аудита](./REVIEW.md). `S136-08` не включён.

| Волна | Зона | Пункты | Коммит зоны | Проверка после интеграции |
|---|---|---|---|---|
| W1 | Z1-SEC-SANDBOX-P0 | 15, 16, 18 | `6cc78a0` + `6dc6b2f` | 141 pytest; 6 pytest после поправки импортов; guards; безопасный запуск с bwrap/seccomp |
| W1 | Z2-SAFETY-LOOP-WIRING | 05, 06, 07, 08, 09, 17, 19, 22 | `ff9340c` | 130 pytest и guards; замер preflight агентом: 30 прогонов, максимум 0,872 мс, 0 вызовов модели |
| W1 | Z3-ELECTRON-P0-BUNDLE | 10, 20, 21 | `ca5053a` | typecheck, 30 Vitest, build, guards; JS 222 376 байт |
| W2 | Z4-CLI-CHAT-WIRING | 01, 02, 03, 04 | `1710cf5` | 46 pytest и guards |
| W2 | Z5-ELECTRON-SIDECAR-E2E | 11, 12 | `08e998d` | 4 pytest, 6 Vitest, 3 Chromium Playwright, typecheck, build и guards |
| W2 | Z6-E2E-HYGIENE | 13, 14 | `8e51032` | 3 pytest, предпросмотр уборки и guards |

В нативном интерфейсе чекпоинты поступают из sidecar, а точка отката отмечается только по подтверждённой записи `write-N` текущего цикла. Идентификатор сообщения локального чата не подменяет этот номер. Аварийное возобновление помечает неопределённый результат действия и не повторяет его автоматически.

## Локальный гейт

| Проверка | Результат |
|---|---|
| `check-docs`, `gen_secret_paths --check`, `secret_scan`, `rename_guard` | Пройдены. Сканер: 4 979 файлов, 183 прежние аттестованные находки, 0 неподтверждённых. После перемещения строк проверены точные хеши существующих находок; новых исключений нет |
| Целевой Python | 296 pytest; отдельно 13 тестов строгой аттестации |
| `harness-app` | Typecheck, 86 файлов / 466 Vitest и `pnpm build` пройдены; два Chromium-сценария фокуса из первого прогона CI перепроверены, 2/2 |
| Размер renderer entry | `index-KW-9sv6u.js`: **224 835 байт**, лимит < 320 000 байт |
| Статический контракт | 9 core-команд и абстрактные сигнатуры `ToolPort` сохранены, `dependencies = []`, новые импорты ядра относительные, в parity-клиенте и server runner нет `max_tokens` |
| Electron-only матрица | План 8/8: `core wheel server backend pg_roundtrip frontend desktop_engine electron` |

Повторная локальная сборка renderer и Python-тесты проверены при том же содержимом исполняемых исходников; последующие изменения касались только точных аттестаций неизменных тестовых строк.

## GitHub Actions на том же SHA

[acceptance.yml, 49397642222](https://github.com/drakezakuru/harness/actions/runs/49397642222): **5/5 success**.

- [`docs-and-guards`](https://github.com/drakezakuru/harness/actions/runs/49397642222/job/152038490315): success.
- [`core-and-wheels`](https://github.com/drakezakuru/harness/actions/runs/49397642222/job/152038490323): success.
- [`server-and-pg`](https://github.com/drakezakuru/harness/actions/runs/49397642222/job/152038490344): success.
- [`desktop-renderer`](https://github.com/drakezakuru/harness/actions/runs/49397642222/job/152038490220): success.
- [`desktop-native`](https://github.com/drakezakuru/harness/actions/runs/49397642222/job/152038489741): success.

[nightly.yml, 49397642183](https://github.com/drakezakuru/harness/actions/runs/49397642183): **success**, `http-502` зелёный, `live` пропущен. Ключ живого провайдера не использован.

## Стоп-точка

Тег `v0.1.4.4` указывает на коммит с документами поверх гейта кода. Запуск release-desktop по тегу должен создать только Draft Release: два Electron DEB, два SPDX, SHA256SUMS, подпись и два документа. Независимая проверка фиксируется отдельной записью в [WORK.md](./WORK.md). Публикация и слияние в `main` требуют отдельного решения владельца.
