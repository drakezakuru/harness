# 0.1.4.0.4 — декомпозиция фаз, волны и брифы субагентов

Источник: `PLAN.md` (2 пункта, решения владельца — «take»). База — вершина `v0.1.4.0-work`
(код `0.1.4.0.3`, тег `v0.1.4.0.3`). Внутренняя semver — `0.1.8`, тег — `v0.1.4.0.4`.
Публикация — отдельное решение владельца.

## 1. Покрытие пунктов (2/2)

| Пункт | Что делаем | Зона |
|---|---|---|
| S133-14 | Сократить OSS-ядро CLI (`sqwidix` wheel) до `run`/`chat`/`sessions`/`surfaces`/`doctor`/`init`/`status`/`cancel`/`plan`; remote/desktop-плоскость (`sync`, `server`, `self-install`, `parity`, `desktop-*`, `execution-policy`, `sidecar`, `handoff` + прочие product-команды вне OSS-ядра) вынести в отдельный пакет/extra `sqwidix-remote` (`harness-remote/`) с регистрацией через entry-points `sqwidix.cli_plugins`. Проверить статическим контрактом `packaging_checks/minimal_cli_wheel.py`. | P1-CLI-EXTRA |
| S134-01 | Переключатель бэкендов в `harness-app` с per-backend scoping: настройки, LLM, MCP и автоматизации привязаны к активному серверу; ключ вводится на экране (только в памяти, без `localStorage`/логов/хардкода). | U1-BACKEND-SWITCH |

## 2. Фазы, зоны, волны

| Волна | Зоны | Зависимости | Примечание |
|---|---|---|---|
| W1 | `P1-CLI-EXTRA` ∥ `U1-BACKEND-SWITCH` | — | `P1-CLI-EXTRA` владеет `harness/`, `harness-remote/`, `scripts/`; `U1-BACKEND-SWITCH` владеет `harness-app/` |
| W2 | `D1` | W1 | Версия `0.1.8`, `check-docs`, четыре guard'а, `acceptance.yml`, тег `v0.1.4.0.4`, Draft Release |

## 3. Зона `P1-CLI-EXTRA` (`S133-14`)

- Взять за основу контракт `origin/preview/v0.1.4.0.4-s133-14-wheel-contract` (`harness/packaging_checks/minimal_cli_wheel.py`, `test_minimal_cli_wheel.py`, `README.md`) и перенести в `harness/packaging_checks/` + интегрировать в тесты.
- Выделить remote/desktop-плоскость и extra-команды в отдельный пакет `harness-remote/` (`sqwidix-remote`), подключаемый к CLI через entry-points `sqwidix.cli_plugins` (и опциональный extra `[remote]` / установку в `scripts/test-installed-wheel.sh` и `scripts/freeze-engine.py`).
- В `harness/src/harness/cli_parser.py` и `cli.py` оставить только core-команды (`run`, `chat`, `sessions`, `surfaces`, `doctor`, `init`, `status`, `cancel`, `plan`), без прямых импортов extra-only модулей. Core-режим (`doctor`, `init`, `run`, `chat`, `sessions`, `surfaces`, `status`, `cancel`, `plan`) не должен требовать SSH, rsync или `[owner]`/`[server]`.
- Сохранить обратную совместимость в source-режиме (`[tool.pytest.ini_options] pythonpath` + editable/installed `sqwidix-remote`) и в desktop/wheel-скриптах (`scripts/freeze-engine.py`, `scripts/test-installed-wheel.sh`, `tests/test_installed_package.py`, `tests/test_installed_server_cli.py`, `.github/workflows/release-desktop.yml`).

## 4. Зона `U1-BACKEND-SWITCH` (`S134-01`)

- Создать store/registry профилей бэкендов (`harness-app/src/renderer/settings/backends.ts` или `studio/backends.ts`) с активным `backendId` и per-backend изоляцией: настройки (`settings`), LLM (`model`), `mcp` и `automations` хранятся в разрезе `backendId`.
- Добавить UI-переключатель бэкендов (в `SettingsView` / шапке настроек и привязка к `GeneralSection`/`ModelsPolicySection`/`McpSection` + панель автоматизаций/scoped настроек).
- Ключ доступа (API key / token) для выбранного бэкенда вводится пользователем на экране (`type="password"`), хранится **исключительно в памяти** (`useState` / in-memory map по `backendId`), никогда не пишется в `localStorage`/`sessionStorage`/URL/логи и не зашивается в код.
- Добавить тесты Vitest в `harness-app/tests/` (переключение бэкендов изолирует настройки/LLM/MCP/автоматизации, ключ не попадает в `localStorage` и сбрасывается/изолируется корректно).
