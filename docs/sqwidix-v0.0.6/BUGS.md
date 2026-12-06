# Sqwidix v0.0.6 — известные дефекты и ограничения

Приоритет: **P0** — блокирует релиз; **P1** — неверный результат/инфраструктура; **P2** — гигиена и воспроизводимость.

## Ограничения окружения

### `V5-BUG-06` — `arm64` собран и подписан в CI, но не проверен на отдельном нативном `arm64`-хосте
- **Где:** `Sqwidix-0.0.6-linux-arm64.deb`, AppImage `arm64`.
- **Суть:** сборка, извлечение payload и проверка `verify_engine` выполняются на CI runner `ubuntu-22.04-arm` (`release-desktop.yml`), однако интерактивный GUI/установка на отдельном физическом `arm64`-хосте не выполнялись.
- **Решение (`WS6`):** зафиксировано как ограничение в `ACCEPTANCE-EVIDENCE.md` по согласованию с владельцем.

### `V6-ENV-01` — особенности окружения на `amazon-kokoleka`
- **Где:** `~/sqwidix-v004.K8CshT/venv` и `~/sqwidix-v006/repo/`.
- **Суть:** editable-установка в `venv` указывает на старый checkout; `pnpm` и `cargo` находятся не в дефолтном `PATH` неинтерактивного SSH, а в инструментарии `~/sqwidix-v004.K8CshT/` и `~/sqwidix-v003.dpoBqc/`.
- **Мера:** при прогоне `pytest` всегда задавать `PYTHONPATH=$PWD/src` и делать `touch` после `rsync`; для `pnpm`/`cargo` подключать `PATH` из `SESSION-HANDOFF.md`.

## Закрытые в `v0.0.6-work` (`WS1`–`WS6`)

### `V5-BUG-02` — нестабильность `nightly` на free-маршруте (исправлено в `WS6`)
- **Где:** `.github/workflows/nightly.yml` (ранее `nightly-v004.yml`), `scripts/run-live-acceptance.sh`, `harness/tests/test_live_provider_source.py`.
- **Исправление:** workflow переименован в `nightly.yml`, ветки `push` обновлены на `[v0.0.6-work, main]`, в `run-live-acceptance.sh` добавлен 1 повтор (через 5 с) при transient-сбое free-маршрута без изменения `http-502` контракта.

### `V6-BUG-01` — `--auto-mode` без `--mode` обходил проверку явного режима (исправлено в `fc4f2fa`)
- **Где:** `harness/src/harness/cli.py`.
- **Суть:** временный fallback `selected_mode = "careful"` при `--auto-mode` ломал `test_permissions_matrix.py::test_intake_and_local_run_require_explicit_mode`.
- **Исправление:** fallback убран; `--auto-mode` требует явный `--mode` (иначе `exit code 2`).

### `V6-BUG-02` — отключение `repeat=True` ломало heartbeat при блокирующем вызове модели (исправлено в `fc4f2fa`)
- **Где:** `harness/src/harness/loop.py`.
- **Суть:** `repeat=False` в `AgentLoop._heartbeat_tick()` останавливал 2-й и последующие импульсы heartbeat (`test_progress_heartbeat.py`).
- **Исправление:** восстановлено `repeat=True` в `loop.py`; дедупликация оставлена на уровне `WorkerProgressIndicator._run` в `tui/chat_repl.py`.
