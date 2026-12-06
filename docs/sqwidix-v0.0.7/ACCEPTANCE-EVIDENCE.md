# Sqwidix v0.0.7 — приёмка

**Статус: `PLANNED` (ожидает выполнения `V7-P0` .. `V7-P5` и `V7-R1` .. `V7-R4`).** База: `v0.0.6` (`4484c92`).

Правило фиксации фактов: только реальные команды, хосты, UTC, SHA, числа и пути к логам/артефактам.

## Матрица v0.0.7

| Фаза | Что проверяется | Статус | Доказательство (заполняется по мере прохождения) |
|---|---|---|---|
| `V7-P0` | чистый venv на VPS, 0 `dead_code`/license warnings, Node 24 actions, AppStream | ⏳ запланировано | — |
| `V7-P1` | `nightly.yml` (`concurrency` + backoff), mock-тест retry, зелёный `live` + `http-502` | ⏳ запланировано | — |
| `V7-R` | ревью-фиксы `v0.0.6`: миграция `0104` + `harness_children.py` (`ChildOutcome` + `cancel`), `wait_ready(cancelled=...)`, `intake.py` (`constraints` + `atomic_write` + non-TTY `defaults_used`), 5 фаз в `observability.py` | ⏳ запланировано | — |
| `V7-P2` | существующие Tauri E2E и Electron E2E на VPS, автоматический `arm64` smoke (`DEB` + `AppImage` + `--no-sandbox` → exit 1) | ⏳ запланировано | — |
| `V7-P3` | `pytest -m server_deps` и backend-тесты `V7-R1` на `amazon-kokoleka` (бенчмарк `[model.mini]` вне скоупа) | ⏳ запланировано | — |
| `V7-P4` | сверка `ui/harness-studio-redesign` | ✅ N/A (`0` коммитов сверх `main`) | `git log main..ui/harness-studio-redesign` пуст; прежнее состояние в `git stash` |
| `V7-P5` | bump `0.0.7` в 6 файлах, Python/Wheel/Vitest/Cargo/4 guards, CI `release-desktop.yml` (`14/14` + Sigstore `Verified OK`), релиз `v0.0.7` (пропуск `v0.0.6`) | ⏳ запланировано | — |
