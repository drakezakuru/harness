# Sqwidix v0.1.5.0 — план (консолидация, подключение модулей, редизайн ленты)

Внутренняя версия пакета: `0.1.21` (после `0.1.4.9` / `0.1.20`).  
База: `main` / `v0.1.4.0-work` на `844145f` (тег `v0.1.4.9`).  
Обязательные правила: A20 (бюджет — время и шаги, токены не лимит), лицензии MIT/Apache-2.0/BSD (Desktop `harness-app` — AGPL-3.0-or-later), без ослабления проверок безопасности (`FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`, `confirm.request`), без логирования секретов, тесты браузера/Electron строго с `--workers=1`.

## Решения владельца по 9 кандидатам `scripts/unwired-allowlist.json`

| Модуль | Решение | Волна |
|---|---|---|
| `harness.secret_manager` | **Подключить** (per-session opaque placeholders в цикле/логах) | W1 |
| `harness.swarm_monitor` | **Подключить** (stall watchdog + `view.json` → правая панель Desktop) | W1 |
| `harness_remote.remote_mode` | **Подключить** (opt-in local/remote SSH host mode) | W2 |
| `harness.ui_cards` | **Подключить** (интерактивные UI-карточки результатов инструментов, строго через `sanitizeCardHtml` / CSP) | W3 |
| `harness.sqlite_store` | **Удалить** (+ удалить связанные тесты и запись из allowlist) | W1 |
| `harness.tool_registry` | **Удалить** (+ удалить связанные тесты и запись из allowlist) | W1 |
| `harness.role_router` | **Удалить** (+ удалить связанные тесты и запись из allowlist) | W1 |
| `harness.tool_passport` | Оставить в allowlist (оптимизация на будущее) | — |
| `harness.skills_kb` | Оставить в allowlist (`skills.root` по умолчанию пуст) | — |

`S136-08` (SWE-bench adapter) остаётся отложенным.

## Редизайн Desktop UI (выбранный фокус)

- **Лента цикла (`CycleFeed` + `ui_cards`)**:
  - свёрнутый по умолчанию прогресс шагов («Выполнено N шагов · изменено M файлов») с явным раскрытием;
  - рендер карточек результатов инструментов (`ui_cards`) через безопасный sandbox / `sanitizeCardHtml`;
  - визуальный акцент на карточках решений (`Approve` / `Diff` / `Stop`).

## Волны работ

### W1 — Чистка allowlist + надёжность и безопасность ядра
- Удалить `harness.sqlite_store`, `harness.tool_registry`, `harness.role_router`, их прямые тесты и записи в `scripts/unwired-allowlist.json`.
- Подключить `harness.secret_manager` в runtime-цикл и маскировку вывода (без утечек секретов в промпты, JSONL и события).
- Подключить `harness.swarm_monitor` для генерации `view.json` и фиксации зависаний субагентов.
- Убрать `harness.secret_manager` и `harness.swarm_monitor` из `scripts/unwired-allowlist.json`.
- Проверки: `pytest` (точечно по затронутым тестам), `python3 scripts/unwired_guard.py`, `python3 scripts/rename_guard.py`.

### W2 — Remote host mode (`harness_remote.remote_mode`)
- Подключить `harness_remote.remote_mode` как opt-in переключатель local/remote SSH host mode (без ослабления границ безопасности и проверки путей).
- Убрать `harness_remote.remote_mode` из `scripts/unwired-allowlist.json`.
- Добавить/обновить unit- и интеграционные тесты режима.
- Проверки: `pytest` (remote/CLI), `python3 scripts/unwired_guard.py`, `./scripts/check-docs`.

### W3 — Карточки `ui_cards` и редизайн ленты цикла (`CycleFeed`)
- Прокинуть `harness.ui_cards` через безопасный контракт (renderer получает только валидированные/санитизированные данные; `sanitizeCardHtml` и CSP сохраняются).
- Переработать `CycleFeed`:
  - сгруппированный свёрнутый прогресс шагов с раскрытием деталей;
  - отображение карточек инструментов (`ui_cards`);
  - чёткий визуальный приоритет для `Approve` / `Diff` / `PermissionCard`.
- Показать статус `swarm_monitor` (`view.json`) в правой панели цикла при наличии активных субагентов.
- Убрать `harness.ui_cards` из `scripts/unwired-allowlist.json`.
- Проверки: `npm run typecheck`, `npm run build`, Vitest (затронутые), Playwright `mockups-visual` + `e2e-electron` строго с `--workers=1`.

### W4 — Сквозная полировка и документация
- Обновить пользовательское руководство и описание возможностей `v0.1.5.0` (включая `docs/sqwidix-v0.1.5.0/USER-GUIDE.md` и `ACCEPTANCE-EVIDENCE.md`).
- Визуальный проход на узких (`320px`, `360px`) и десктопных (`1280px`) экранах (EN/RU, светлая/тёмная темы).

### D1 — Выпуск `0.1.5.0` (внутр. `0.1.21`)
- Бамп версий `0.1.20` → `0.1.21`.
- Полный CI `Sqwidix Acceptance Gate` **5/5 success**.
- Аннотированный тег `v0.1.5.0` и Draft Release (`sha256sum --check --strict`, `cosign verify-blob --bundle`, `cmp -s` документов).
- Публикация релиза и слияние в `main` — только по подтверждению владельца.

## Критерии готовности
- `scripts/unwired-allowlist.json` очищен от 7 записей (4 подключены, 3 удалены); остались только серверные/распределённые модули + `tool_passport` + `skills_kb`.
- `unwired_guard.py`, `rename_guard.py`, `check-docs`, `typecheck`, `build`, целевые pytest/Vitest/Playwright/Electron e2e — зелёные.
- В `CycleFeed` по умолчанию свёрнут прогресс шагов, подключены безопасные карточки `ui_cards`, усилен акцент на `Approve`/`Diff`.
- Draft Release `v0.1.5.0` собран и проверен.
