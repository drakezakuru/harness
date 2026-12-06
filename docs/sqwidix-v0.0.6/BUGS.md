# Sqwidix v0.0.6 — известные дефекты и ограничения

Приоритет: **P0** — блокирует релиз; **P1** — неверный результат/инфраструктура; **P2** — гигиена и воспроизводимость.

## Открытые (перенос в `WS6`)

### `V5-BUG-02` — нестабильность `nightly` на free-маршруте
- **Где:** `.github/workflows/nightly-v004.yml`, `scripts/run-live-acceptance.sh`, `live_provider.py`.
- **Суть:** `free/deepseek/...:free` периодически возвращает 503; имя и ветка workflow остались от v0.0.4.
- **План (`WS6`):** согласовать с владельцем маршрут или retry-окно, обновить workflow на актуальную ветку и добиться зелёного `live` + `http-502`.

### `V5-BUG-06` — `arm64` собран и подписан в CI, но не проверен на реальном `arm64`-хосте
- **Где:** `Sqwidix-0.0.6-linux-arm64.deb`, AppImage `arm64`.
- **Суть:** в v0.0.5 установка и запуск `arm64` на нативном ARM64-железе не выполнялись.
- **План (`WS6`):** выполнить smoke-установку и sandbox-проверку (`--no-sandbox` -> exit 1) на `arm64`-хосте или явно зафиксировать ограничение в `ACCEPTANCE-EVIDENCE.md`.

### `V6-ENV-01` — особенности окружения на `amazon-kokoleka`
- **Где:** `~/sqwidix-v004.K8CshT/venv` и `~/sqwidix-v006/repo/`.
- **Суть:** editable-установка в `venv` указывает на старый checkout; `pnpm` и `cargo` находятся не в дефолтном `PATH` неинтерактивного SSH, а в инструментарии `~/sqwidix-v004.K8CshT/` и `~/sqwidix-v003.dpoBqc/`.
- **Мера:** при прогоне `pytest` всегда задавать `PYTHONPATH=$PWD/src` и делать `touch` после `rsync`; для `pnpm`/`cargo` подключать `PATH` из `SESSION-HANDOFF.md`.

## Закрытые в `v0.0.6-work` (`WS1`–`WS5`)

### `V6-BUG-01` — `--auto-mode` без `--mode` обходил проверку явного режима (исправлено в `fc4f2fa`)
- **Где:** `harness/src/harness/cli.py`.
- **Суть:** временный fallback `selected_mode = "careful"` при `--auto-mode` ломал `test_permissions_matrix.py::test_intake_and_local_run_require_explicit_mode`.
- **Исправление:** fallback убран; `--auto-mode` требует явный `--mode` (иначе `exit code 2`).

### `V6-BUG-02` — отключение `repeat=True` ломало heartbeat при блокирующем вызове модели (исправлено в `fc4f2fa`)
- **Где:** `harness/src/harness/loop.py`.
- **Суть:** `repeat=False` в `AgentLoop._heartbeat_tick()` останавливал 2-й и последующие импульсы heartbeat (`test_progress_heartbeat.py`).
- **Исправление:** восстановлено `repeat=True` в `loop.py`; дедупликация оставлена на уровне `WorkerProgressIndicator._run` в `tui/chat_repl.py`.
