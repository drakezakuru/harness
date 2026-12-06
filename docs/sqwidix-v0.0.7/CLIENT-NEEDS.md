# Sqwidix v0.0.7 — требования владельца и цели релиза

Источники: [PLAN.md](./PLAN.md), [BUGS.md](./BUGS.md), [ACCEPTANCE-EVIDENCE v0.0.6](../sqwidix-v0.0.6/ACCEPTANCE-EVIDENCE.md), [ОСТАТОК-HARNESS.md](../ОСТАТОК-HARNESS.md).

## 1. Инфраструктурные и стабилизационные требования (`V7-P0`, `V7-P1`)

1. **Автоматический `nightly.yml` без гонок:** параллельные push в `main` и рабочую ветку не должны ронять `live` из-за конкуренции на free-маршруте (`concurrency` + backoff для transient `429`/`503`, сохранение строгого `http-502`).
2. **Чистая сборка без предупреждений:** устранить `Node.js 20` deprecation в CI, `desktop_env` `dead_code` в Rust, `project.license` deprecation в `pyproject.toml`, AppStream warning в AppImage и `HARNESS_*` deprecation в тестах.
3. **Воспроизводимый VPS-стенд:** чистый `~/sqwidix-v007/venv` на `amazon-kokoleka` без ручного `touch` и старого пути `~/sqwidix-v004.K8CshT/venv`.

## 2. Закрытие замечаний код-ревью `v0.0.6` (`V7-R1` .. `V7-R4`)

4. **Реальные метрики и отмена серверных детей (`V7-BUG-06`):** Alembic-миграция `0104` добавляет поля usage/profile в `harness_results`, `harness_children.py` передаёт их в `ChildOutcome` и реализует `cancel()`, а `ServerChildren.cancel_children()` реально вызывается без тихого проглатывания исключений.
5. **Полное окно ожидания и `--auto-mode` (`V7-BUG-07`, `V7-BUG-08`):** стартовое ожидание прерывается по отмене, `wait_window_s` работает из `harness.toml` и на одной модели; `--auto-mode` собирает `constraints`, корректно определяет отсутствие `project`, пишет `task_contract.json` атомарно (`0600`) и при пустом non-TTY `stdin` фиксирует `defaults_used=true` + warning в `stderr`.
6. **Единый формат 5 состояний прогресса (`V7-BUG-09`):** в `observability.py` описаны `question`, `child_running`, `waiting_model`, `cancelled` с причиной и `completed` со ссылками — используются в `tui/chat_repl.py` и CLI (`--json` + текст) без изменения замороженного Desktop IPC.

## 3. E2E, `arm64` smoke и серверный контур (`V7-P2`, `V7-P3`)

7. **Существующие E2E на VPS (`V7-P2-01`):** прогон Tauri E2E и Electron E2E на `amazon-kokoleka` с 0 пропусков.
8. **Автоматический `arm64` smoke (`V5-BUG-06` / `V7-P2-02`):** проверка `Sqwidix-0.0.7-linux-arm64.deb`, `.AppImage` и `--no-sandbox` → `exit 1` в CI (`ubuntu-22.04-arm`) / QEMU `aarch64`.
9. **Серверный контур `server_deps` (`V7-P3`):** прогон `pytest -m server_deps` на `amazon-kokoleka` с проверкой `V7-R1` и восстановления чекпоинтов. *(Бенчмарк `[model.mini]` и `V7-P4` убраны из скоупа `v0.0.7`.)*

## 4. Релизный гейт (`V7-P5`)

10. **Полная матрица и подпись (пропуск `v0.0.6`):** публичный релиз `v0.0.6` не создаётся; bump `0.0.7` в 6 файлах, 4 локальных guard, полная регрессия на `amazon-kokoleka`, CI `release-desktop.yml` (`14/14` `SHA256SUMS` + keyless Sigstore `Verified OK`) — публикация `v0.0.7` только по отдельному разрешению владельца.
