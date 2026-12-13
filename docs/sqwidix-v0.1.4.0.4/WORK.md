# Журнал работ Sqwidix v0.1.4.0.4 (`0.1.8`)

**Дата:** 2026-12-13  
**Ветка:** `v0.1.4.0-work`  
**Финальный гейт-SHA кода:** `1baca9b` (`54d6d60` + правки CI-регрессий)

## Хронология

1. **Инициализация (`45859c5`)**: закрыта `0.1.4.0.3` в `docs/PLAN-QUEUE.md`, открыта `0.1.4.0.4`, подготовлена декомпозиция в [PHASES.md](./PHASES.md) на параллельные зоны `P1-CLI-EXTRA` (`S133-14`) и `U1-BACKEND-SWITCH` (`S134-01`).
2. **Параллельная реализация W1**:
   - `impl/0.1.4.0.4-U1-BACKEND-SWITCH` (`a8bdbe1`): `backends.ts`, `BackendSwitcher.tsx`, per-backend изоляция в `studio.tsx` и секциях настроек, `tests/ui/backend-switcher.test.tsx` (83 files / 439 vitest passed, `typecheck` ok). Слита в `v0.1.4.0-work`.
   - `impl/0.1.4.0.4-P1-CLI-EXTRA` (`992000d`): `cli_plugins.py`, `cli_extras.py`, `harness-remote/` (`sqwidix-remote`), сокращение ядра CLI до 9 команд, перенос 17 модулей в `harness_remote`, `packaging_checks/minimal_cli_wheel.py` (`test-installed-wheel.sh` 5/5, 140 целевых pytest). Слита в `v0.1.4.0-work`.
3. **Поднятие версии и гейт (`54d6d60` → `1baca9b`)**:
   - Версия поднята с `0.1.7` до `0.1.8` в `harness`, `harness-remote`, `harness-app`, `Cargo.toml`/`Cargo.lock`, `tauri.conf.json`, `Sqwidix.appdata.xml`, `CHANGELOG.md`, `scripts/check-docs`.
   - Первый прогон `acceptance.yml` выявил 6 сбоев в `core-and-wheels`, 1 в `desktop-native` (`cycle_runtime.rs` не добавлял `harness-remote/src` в `sys.path`) и 5 в `desktop-renderer` (переполнение ширины диалога настроек на `320×568`/`360×640`/`390×800`).
   - Все причины исправлены в `1baca9b` (обработка `_PROJECT_COMMANDS` для плагинов и динамический lookup `_CORE_HANDLERS` в `cli.py`, `-S` изоляция в `test_minimal_cli_wheel.py`, `os` в `test_hparity_e2e_acceptance.py`, учёт `harness_remote` в `test_jev.py`, `test_surfaces_plan_merge.py`, `sys.path` в `cycle_runtime.rs`, адаптивная сетка `.studio-settings` в `settings.css`).
   - Повторный прогон `acceptance.yml` `49127267332` — **5/5 job success**, `nightly.yml` `49127267451` (`scenario=http-502`) — **success**.
4. **Закрытие релиза и тег `v0.1.4.0.4`**:
   - Подготовлены `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`; статус `0.1.4.0.4` переводится в `done` после независимой проверки Draft Release.
