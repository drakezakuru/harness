# Sqwidix v0.1.0 — проверяемые критерии приёмки

**Статус: в работе.** Базовый коммит из плана — `7b267d1`. Ветка — `v0.1.0-work`.

| Фаза | Критерии приёмки | Статус | Доказательство |
|---|---|---|---|
| `V10-P0` | `grep`/`search_text` в `actions.py`/`tools.py` (guard секретов + `redact_text` + `untrusted`); построчный `read` с отдельным ключом `ReadTracker`; нормализация плоского `finish` только для `finish`; `SQWIDIX_API_KEY=` в `config.py` + `model.py:81` + `test_roles_eval_benchmark.py:119` + Desktop; `skills_progressive.py` `LOGGER`; `mcp_call` `arguments`; `sqwidix init`/`run` first-run + удаление `/compact`, `local`, `--task` | Реализовано, точечные проверки прошли | 77 тестов инструментов, CLI, прав и MCP, ещё 8 тестов поиска, протокола и первого запуска. Четыре локальных guards прошли. Полная матрица указана в P4. |
| `V10-P1` | `BoundedSemaphore` в `ChildManager._run_batch` + тест потолка/отмены; `model_orchestrator.py` очищен от неиспользуемого движка без поломки `loop.py`; фиксы `harness_runtime.py`, `harness_control.py`, `harness_autopilot_status.py` | ⏳ запланировано | — |
| `V10-P2` | `code_action.py` pre-probe `unshare --net -- true` + честный `network_disabled=False` (`REPO-04` `7/7`); `live_provider.py` + `test_roles_eval_benchmark.py` (`REPO-06` PASS); архивирован `checks/real_scenario.py`; удалены `controller/autopilot.py` и устаревшие `.patch`/Kokoleka-артефакты в `deploy/` | ⏳ запланировано | — |
| `V10-P3` | `ModelConnectionForm.tsx` (пресеты, спойлер, `fallbackModelKeyId`, проверка `Model ID` в `model.test`), `StatusCard.tsx` (`.cy-*` CSS `44px`, RU-локализация, ARIA), `e2e-tauri` (`401/503/429`) + `provider.fallback` + `child.started`/`finished` в обоих E2E; разбиение `cli.py` и `chat_repl.py`, убран `zaebal_*` в `hooks.py`, обновлены `surfaces.py` и `skills_marketplace.py` | ⏳ запланировано | — |
| `V10-P4` | Бенчмарки (`CAN-01..03`, `REPO-02..06`, `Hermes`, `Gemini`) → `BENCHMARK-RESULTS.md`; bump `0.1.0`; матрица на `amazon-kokoleka`; 4 guards; зелёные CI + `release-desktop.yml` | ⏳ запланировано | — |
