# Sqwidix 0.1.4.4 — промпт цели (`/goal`)

```text
/goal Выполни версию Sqwidix `0.1.4.4` (внутр. `0.1.15`) в `/home/deck/Desktop/sqwidix` на ветке `v0.1.4.0-work` строго по `docs/PLAN-QUEUE.md`, `docs/sqwidix-v0.1.4.4/REVIEW.md`, `docs/sqwidix-v0.1.4.4/PLAN.md`, `docs/sqwidix-v0.1.4.4/decisions.json` и `docs/sqwidix-v0.1.4.4/PHASES.md` (все 22 пункта `W044-01`..`W044-22`, включая все 7 P0 и 8 P1 находок аудита; `S136-08` не включать без запроса владельца).

Организация и неизменные правила:
- Веди зоны параллельно субагентами (до 3 одновременно, отдельные worktree `impl/0.1.4.4-<зона>`) по волнам W1 (`Z1-SEC-SANDBOX-P0`, `Z2-SAFETY-LOOP-WIRING`, `Z3-ELECTRON-P0-BUNDLE`) → W2 (`Z4-CLI-CHAT-WIRING`, `Z5-ELECTRON-SIDECAR-E2E`, `Z6-E2E-HYGIENE`) → `D1-GATE`, вливая последовательно с целевыми тестами и 4 guards.
- Сохраняй `dependencies = []` в `harness/pyproject.toml`, A20 (только `seconds` и `steps`/`cycles`, без `max_tokens`), неизменность 9 core-команд в `cli_parser.py` и абстрактных сигнатур `ToolPort`, относительные импорты в `harness/src/harness/*.py`, Electron-only матрицу 8/8 и главный чанк `index-*.js < 320 kB`.
- Полный DoD: локальный гейт (`check-docs`, `gen_secret_paths`, `secret_scan`, `rename_guard`, targeted `pytest`, `harness-app` `typecheck`/`vitest`/`pnpm build`), зелёные `acceptance.yml` (5/5) и `nightly.yml` на финальном гейт-SHA, `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, аннотированный тег `v0.1.4.4` на docs-коммите, сборка `release-desktop.yml` и независимая проверка Electron-only Draft Release (8 вложений: `sha256sum --check --strict` 4/4, `cosign verify-blob`, `.deb` metadata `0.1.15`, `cmp -s`), обновление `docs/PLAN-QUEUE.md` (`done`).
- Публикацию Draft Release и слияние в `main` НЕ выполнять без отдельного решения владельца — остановись с итоговой сводкой.
```
