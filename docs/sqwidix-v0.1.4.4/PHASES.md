# 0.1.4.4 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` (после закрытия `0.1.4.3`)  
**Внутренняя версия:** `0.1.15` (тег `v0.1.4.4`, Electron-only Draft Release; правило `v0.1.4.*` → `0.1.(11+n)` уже в `.github/workflows/release-desktop.yml`)  
**Машинный источник:** `docs/sqwidix-v0.1.4.4/decisions.json` (**14** пунктов)

## Ограничения

- **Неизменные правила**: `harness/pyproject.toml` сохраняет `dependencies = []`; A20 (только `seconds` и `steps`/`cycles`); сигнатуры абстрактных методов `ToolPort` неизменны (`test_port_surface.py`); 9 core-команд в `cli_parser.py` неизменны (`test_minimal_cli_wheel.py`); относительные импорты в `harness/src/harness/*.py` (`rename_guard.py`); `index-*.js < 420 kB` (`verify-build.mjs`).

## Декомпозиция на непересекающиеся зоны (5 зон + гейт D1)

| Волна | Зона / ветка | Пункты (14) | Владение файлами |
|---|---|---|---|
| W1 | `Z1-CLI-CHAT-WIRING` (`impl/0.1.4.4-Z1-CLI-CHAT-WIRING`) | `W044-01`, `W044-02`, `W044-03`, `W044-04` (4) | `cli_extras.py`, `cli.py`, `cli_plugins.py`, `tui/chat_repl.py`, `tests/test_v0144_z1_cli_chat.py` |
| W1 | `Z2-LOOP-PORT-WIRING` (`impl/0.1.4.4-Z2-LOOP-PORT-WIRING`) | `W044-05`, `W044-06`, `W044-07`, `W044-08`, `W044-09` (5) | `loop.py`, `tools.py`, `mcp_stdio.py`, `tests/test_v0144_z2_loop_port.py` |
| W1 | `Z3-ELECTRON-BUNDLE` (`impl/0.1.4.4-Z3-ELECTRON-BUNDLE`) | `W044-10` (1) | `harness-app/src/renderer/shell/StudioShell.tsx`, `harness-app/src/renderer/components/**`, `harness-app/tests/**` |
| W2 | `Z4-ELECTRON-SIDECAR-E2E` (`impl/0.1.4.4-Z4-ELECTRON-SIDECAR-E2E`) | `W044-11`, `W044-12` (2) | `harness-remote/src/harness_remote/sidecar.py`, `harness-app/src/main/**`, `harness-app/src/preload/**`, `harness-app/src/renderer/shell/ConversationPane.tsx`, `harness-app/e2e/**` |
| W2 | `Z5-E2E-HYGIENE` (`impl/0.1.4.4-Z5-E2E-HYGIENE`) | `W044-13`, `W044-14` (2) | `harness/tests/test_v0144_e2e_wiring.py`, `scripts/cleanup-worktrees.sh` (новый) |
| W3 | `D1-GATE` | Интеграция, бамп `0.1.14` → `0.1.15`, `CHANGELOG.md`, локальный + CI гейт (`acceptance.yml` 5/5 + `nightly.yml`), docs (`ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`), тег `v0.1.4.4`, Draft Release + независимая проверка | `pyproject.toml`, `package.json`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.4/*` |

## Порядок слияния и проверки

1. Волна W1 (`Z1`, `Z2`, `Z3`) выполняется параллельно в отдельных worktree `/home/deck/.cache/sqwidix-v0140/w-0144-z{1,2,3}` от вершины `v0.1.4.0-work`, затем сливается последовательно с таргетными `pytest` / `vitest` / `build` и 4 guards.
2. Волна W2 (`Z4`, `Z5`) ответвляется от обновлённой вершины `v0.1.4.0-work` (уже содержащей разгруженный `index-*.js` из `Z3` и подключённые CLI/Loop из `Z1`/`Z2`), сливается последовательно.
3. `D1-GATE`: бамп `0.1.15`, полный локальный + CI гейт, docs-коммит, аннотированный тег `v0.1.4.4`, независимая проверка 8 вложений Electron-only Draft Release, обновление `docs/PLAN-QUEUE.md` (`done`). Публикация — отдельное решение владельца.
