# Sqwidix v0.0.7 — автоматизация стендов, гигиена сборки, фиксы `v0.0.6` и релиз

> **Состояние на входе.** `v0.0.6` (`4484c92`, тег `v0.0.6`) прошёл базовую сборку и оффлайн-тесты (`2398 passed`, Wheel `5`, Vitest `411`, Cargo `27`, `release-desktop.yml` `47644473845` `14/14` + Sigstore `Verified OK`), однако **публичный GitHub Release `v0.0.6` пропускается**: тег `v0.0.6` остаётся внутренним, а следующим публичным релизом выходит **`v0.0.7`** (последний публичный релиз на GitHub — `v0.0.5`).
>
> **Пробелы на входе.** Параллельный push в `main` и рабочую ветку вызывает коллизию `nightly.yml` на free-маршруте; `arm64` не прошёл автоматический smoke; есть предупреждения сборки/тестов (`Node.js 20`, `desktop_env` `dead_code`, `pyproject.toml` `project.license`, AppStream metadata, deprecated env-префиксы в тестах); по итогам код-ревью `v0.0.6` выявлены недоделки (`V7-BUG-06`..`V7-BUG-09`: `harness_children.py` не передаёт метрики/отмену в `ChildOutcome`, `wait_ready` без `cancelled`, `intake.py` без `constraints`, в TUI и CLI нет 5 единых состояний прогресса); Tauri/Electron E2E и `pytest -m server_deps` требуют актуального прогона на `amazon-kokoleka`.
>
> **Вне рамок `v0.0.7`:** публикация GitHub Release `v0.0.6`, бенчмарк `[model.mini]` против Hermes/Gemini CLI (отложено), интеграция `ui/harness-studio-redesign` (в ветке `0` уникальных коммитов сверх `main`; закрыто).

## Навигация

- [PLAN.md](./PLAN.md) — пошаговый автоматизированный план `V7-P0` .. `V7-P5` и фаза ревью-фиксов `V7-R1` .. `V7-R4`.
- [CLIENT-NEEDS.md](./CLIENT-NEEDS.md) — требования владельца и критерии готовности `v0.0.7`.
- [BUGS.md](./BUGS.md) — аудит открытых дефектов, предупреждений и техдолга на входе.
- [REMAINING.md](./REMAINING.md) — чеклист готовности по фазам `V7-P0` .. `V7-P5`.
- [SESSION-HANDOFF.md](./SESSION-HANDOFF.md) — хосты, пути, команды автоматического прогона и инварианты.
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) — шаблон матрицы приёмки для фиксации фактов.
- [USER-GUIDE.md](./USER-GUIDE.md) — черновик руководства пользователя `0.0.7` (обновление `0.0.6 → 0.0.7`, Sigstore `@refs/tags/v0.0.7`).

---

## Решения (`V7-D1` .. `V7-D10`)

| ID | Решение | Значение |
|---|---|---|
| **`V7-D1`** | **Пропуск релиза `v0.0.6`** | Тег `v0.0.6` остаётся внутренним; публичный GitHub Release `v0.0.6` не создаётся. Следующий публичный релиз — `v0.0.7` (апгрейд с `0.0.5`/`0.0.6`). |
| **`V7-D2`** | **Изоляция `nightly` от гонок** | `nightly.yml` сохраняет `free/deepseek/...:free`, сериализует `live` через `concurrency` и делает backoff (`15s/30s`) только при transient `429`/`503` без ослабления `http-502`. |
| **`V7-D3`** | **Чистое окружение на VPS** | На `amazon-kokoleka` создаётся чистый `~/sqwidix-v007/venv` и единый bootstrap-скрипт вместо `V6-ENV-01`. |
| **`V7-D4`** | **Нулевой шум предупреждений** | Убираются `Node.js 20` deprecation в CI, `dead_code` в Rust, `project.license` deprecation в `pyproject.toml`, AppStream warning. |
| **`V7-D5`** | **Alembic-миграция `0104` для `WS4`** | Метрики детей (`tokens_in`, `tokens_out`, `unknown_usage`, `usd`, `elapsed_s`, `model_profile`) добавляются явной миграцией `0104` в `harness_results` (INSERT-only, с сохранением guard-триггера). |
| **`V7-D6`** | **Non-TTY в `--auto-mode`** | При pipe `stdin` читает строки; при пустом `stdin`/EOF в non-TTY выставляет `defaults_used=true` в `task_contract.json` (`atomic_write`, `0600`) и пишет предупреждение в `stderr`. |
| **`V7-D7`** | **Единый формат 5 фаз (`V7-R4`)** | 5 состояний прогресса оформляются в `observability.py` и используются в `WorkerProgressIndicator` (`tui/chat_repl.py`) и CLI (`--json` + текст) без изменения замороженного Desktop IPC. |
| **`V7-D8`** | **Lean E2E, `server_deps` и `arm64` smoke** | На `amazon-kokoleka` прогоняются существующие Tauri/Electron E2E и `pytest -m server_deps`; `arm64` проверяется автоматическим smoke в CI (`ubuntu-22.04-arm`) / QEMU `aarch64` (`DEB` + `AppImage` + `--no-sandbox` → `exit 1`). Бенчмарк `[model.mini]` и `V7-P4` убраны из скоупа `v0.0.7`. |
| **`V7-D9`** | **Замороженный IPC и sandbox** | Замороженные IPC-каналы и preload bridge (см. `docs/sqwidix-v0.0.5/PLAN.md`) не переименовываются; `--no-sandbox` и опасные WebKit-env запрещены. |
| **`V7-D10`** | **Публикация только с подтверждения** | `git push`, тег `v0.0.7` и GitHub Release выполняются только после отдельного явного разрешения владельца. |
