# Sqwidix v0.1.5.1 — Журнал работ (`WORK.md`)

Ветка: `v0.1.5.1-work` (база: `v0.1.5.0` / `e2f8550`)  
Внутренняя версия пакета: `0.1.51`  
План: [PLAN.md](./PLAN.md)

## Статус волн

- [x] **W1** — Реальное подключение хелперов `v0.1.5.0` в runtime (`loop.py`/`children.py`/`cli_extras.py`) и CLI через `runtime_context.py`.
- [ ] **W2** — Полная интеграция Desktop UX (`Composer`, Model Picker, Код-ревью, Command Center, `CycleFeed`, `LeftSidebar`, `attentionNotify`, Electron e2e).
- [ ] **W3** — Полная миграция legacy `.ss-*` → `.sx-*` и упрощение Home.
- [ ] **W4** — Новое ядро роя `v0.1.5.1` (`Mission Contract`, wave scheduler + DAG lock-and-claim, peer mailboxes `0600`, forking/Arena, stacked diffs/inline comments).
- [ ] **W5** — Память, диагностика, провайдеры и MCP (`tiered memory`, `/handoff`, `Architect/Editor`, LSP/Tree-sitter, `Librarian`, key rotation, proxy injection, MCP 2026, OTel waterfall).
- [ ] **W6** — Автономное UX/UI-тестирование и удалённые сценарии (UI self-test, `ctrl+t`, SSH `Takeover` + `pair`, Adversary/Idle queue, Telegram steering).
- [ ] **D1** — Бамп `0.1.51`, docs, CI `Sqwidix Acceptance Gate` 5/5, тег `v0.1.5.1`, Draft Release проверка.

## Результаты проверок по волнам

### W1
- Добавлен `harness/src/harness/runtime_context.py` (единый тонкий координатор, `PRODUCT_MODULES` в `_m_imports.py`) — `loop.py` увеличен лишь на ~23 строки, `children.py` получил `_get_runtime()`, `_refresh_swarm_view()`, каскадный `cancel_spawn_tree`, `cli_extras.py` — `--work-profile` и `--standalone`.
- `pytest -q harness/tests/test_v0151_w1.py harness/tests/test_v0150_w1.py harness/tests/test_v0150_w2.py harness/tests/test_phase_m_architecture.py harness/tests/test_minimal_cli_wheel.py`: **33 passed (4.07s)**.
- `unwired_guard.py`: **OK** (235 modules, 203 reachable, 32 allowlisted, 0 errors).
- `rename_guard.py`: **OK** (445 files, no unreviewed identifiers).
