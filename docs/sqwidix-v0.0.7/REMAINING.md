# Sqwidix v0.0.7 — статус готовности

**Состояние на 2026-12-06:** создан полный план и комплект документации `docs/sqwidix-v0.0.7/` на базе `v0.0.6` (`4484c92`), дополненный замечаниями код-ревью `v0.0.6`. Локальный репозиторий `/home/deck/Desktop/sqwidix` переведён на ветку `v0.0.7-work`. Разработка фаз `V7-P0` .. `V7-P5` и `V7-R1` .. `V7-R4` ещё не начиналась.

## План работ (`V7-P0`, `V7-P1`, `V7-R1`..`V7-R4`, `V7-P2`..`V7-P5`)

- **⏳ `V7-P0` — Чистое окружение и гигиена сборки:**
  - `V7-P0-01`: чистый `~/sqwidix-v007/venv` + bootstrap на `amazon-kokoleka` (`V6-ENV-01`);
  - `V7-P0-02`: убрать `dead_code` warning `desktop_env` в `desktop_data.rs`;
  - `V7-P0-03`: SPDX `project.license` в `pyproject.toml` + `SQWIDIX_*` в тестах;
  - `V7-P0-04`: Node 24 SHA-пины в CI workflows + `acceptance-v004.yml` → `acceptance.yml`;
  - `V7-P0-05`: AppStream метаданные `Sqwidix.appdata.xml`.
- **⏳ `V7-P1` — Стабилизация `nightly.yml` и `live_eval`:**
  - `concurrency` для сериализации `live`, backoff при `429`/`503`, mock-тест retry-обёртки.
- **⏳ `V7-R1` .. `V7-R4` — Фиксы по код-ревью `v0.0.6` (`V7-BUG-06` .. `V7-BUG-09`):**
  - `V7-R1`: Alembic-миграция `0104` + `HarnessResult`/`ChildView`/`_outcome()` и `cancel()` в `harness_children.py`, вызов и обработка ошибок в `ServerChildren.cancel_children()`;
  - `V7-R2`: `wait_ready(cancelled=...)`, `wait_window_s` в `harness.toml` и single-model, события ожидания в observer/UI;
  - `V7-R3`: `constraints` и фикс `project` в `intake.py`, `atomic_write` (`0600`) для `task_contract.json`, non-TTY `defaults_used=true` + warning в `stderr`;
  - `V7-R4`: единый формат 5 состояний прогресса в `observability.py` → `tui/chat_repl.py` и CLI (`--json` + текст) без правки замороженного Desktop IPC.
- **⏳ `V7-P2` — Существующие E2E и `arm64` smoke:**
  - `V7-P2-01`: существующие Tauri E2E и Electron E2E на `amazon-kokoleka`;
  - `V7-P2-02`: автоматический `arm64` smoke (`.deb`, `.AppImage`, `--no-sandbox` → `exit 1`) в CI `ubuntu-22.04-arm` / QEMU `aarch64`.
- **⏳ `V7-P3` — Серверный контур `server_deps`:**
  - `V7-P3-01`: прогон `pytest -m server_deps` на `amazon-kokoleka` (бенчмарк `[model.mini]` вынесен из `v0.0.7`).
- **✅ `V7-P4` — Сверка `ui/harness-studio-redesign`:**
  - N/A (`0` уникальных коммитов сверх `main`; старое грязное дерево в `git stash`).
- **⏳ `V7-P5` — Bump `0.0.7`, полная матрица и публичный релиз:**
  - пропуск GitHub Release `v0.0.6`; bump `0.0.7` в 6 файлах, 4 guards, полный прогон на `amazon-kokoleka`, CI `release-desktop.yml` (`14/14` + Sigstore `Verified OK`) и релиз `v0.0.7` по разрешению владельца.
