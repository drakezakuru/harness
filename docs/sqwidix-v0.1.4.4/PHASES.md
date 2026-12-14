# 0.1.4.4 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` (после закрытия `0.1.4.3` и аудита [REVIEW.md](./REVIEW.md))  
**Внутренняя версия:** `0.1.15` (тег `v0.1.4.4`, Electron-only Draft Release)  
**Машинный источник:** `docs/sqwidix-v0.1.4.4/decisions.json` (**22** пункта: 7 P0 + 8 P1 + 5 P2 + сквозная интеграция и E2E)

## Декомпозиция на непересекающиеся зоны (6 зон в 2 волнах + гейт D1)

| Волна | Зона / ветка | Пункты (22) | Владение файлами |
|---|---|---|---|
| W1 | `Z1-SEC-SANDBOX-P0` (`impl/0.1.4.4-Z1-SEC-SANDBOX-P0`) | `W044-15`, `W044-16`, `W044-18` (3) | `linux_sandbox.py`, `plugin_package.py`, `network_gate.py`, `memory_mirror.py`, `harness-remote/src/harness_remote/{parity_client,server_runtime}.py`, `tests/test_v0144_z1_sec_p0.py` |
| W1 | `Z2-SAFETY-LOOP-WIRING` (`impl/0.1.4.4-Z2-SAFETY-LOOP-WIRING`) | `W044-17`, `W044-19`, `W044-05`, `W044-06`, `W044-07`, `W044-08`, `W044-09`, `W044-22` (8) | `safety.py`, `loop.py`, `tools.py`, `mcp_stdio.py`, `cron_runner.py`, `secret_manager.py`, `secret_tags.py`, `acceptance.py`, `tui/ansi_sanitize.py`, `snapshot.py`, `rewind.py`, `tests/test_v0144_z2_loop_safety.py` |
| W1 | `Z3-ELECTRON-P0-BUNDLE` (`impl/0.1.4.4-Z3-ELECTRON-P0-BUNDLE`) | `W044-20`, `W044-10`, `W044-21` (3) | `harness-app/vite.config.ts`, `harness-app/src/renderer/components/{InteractiveReplyCard,LocalReplyCard}.tsx`, `harness-app/src/renderer/shell/{StudioShell,ConversationPane,CheckpointRail,fileClaims}.ts*`, `harness-app/src/renderer/cycle/store.tsx`, `harness-app/tests/**` |
| W2 | `Z4-CLI-CHAT-WIRING` (`impl/0.1.4.4-Z4-CLI-CHAT-WIRING`) | `W044-01`, `W044-02`, `W044-03`, `W044-04` (4) | `cli_extras.py`, `cli.py`, `cli_plugins.py`, `tui/chat_repl.py`, `btw.py`, `tests/test_v0144_z4_cli_chat.py` |
| W2 | `Z5-ELECTRON-SIDECAR-E2E` (`impl/0.1.4.4-Z5-ELECTRON-SIDECAR-E2E`) | `W044-11`, `W044-12` (2) | `harness-remote/src/harness_remote/sidecar.py`, `harness-app/src/shared/bridge-contract.json`, `harness-app/src/main/**`, `harness-app/src/preload/**`, `harness-app/src/renderer/shell/{Composer,StudioShell,ConversationPane}.tsx`, `harness-app/e2e/**` |
| W2 | `Z6-E2E-HYGIENE` (`impl/0.1.4.4-Z6-E2E-HYGIENE`) | `W044-13`, `W044-14` (2) | `harness/tests/test_v0144_e2e_wiring.py`, `scripts/cleanup-worktrees.sh` |
| W3 | `D1-GATE` | Интеграция, бамп `0.1.14` → `0.1.15`, `CHANGELOG.md`, локальный + CI гейт (`acceptance.yml` 5/5 + `nightly.yml`), docs (`ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`), тег `v0.1.4.4`, Draft Release + независимая проверка | `pyproject.toml`, `package.json`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.4/*` |

## Порядок слияния и проверки

1. Волна W1 (`Z1`, `Z2`, `Z3`) идёт параллельно в отдельных worktree `/home/deck/.cache/sqwidix-v0140/w-0144-z{1,2,3}` и сливается последовательно с таргетными `pytest` / `vitest` / `pnpm build` и 4 guards.
2. Волна W2 (`Z4`, `Z5`, `Z6`) ответвляется от обновлённой вершины `v0.1.4.0-work` после слияния W1 и сливается последовательно.
3. `D1-GATE`: бамп `0.1.15`, проверка `index-*.js < 320 kB`, полный локальный + CI гейт, docs-коммит, аннотированный тег `v0.1.4.4`, независимая проверка 8 вложений Draft Release, обновление `docs/PLAN-QUEUE.md` (`done`). Публикация — отдельное решение владельца.
