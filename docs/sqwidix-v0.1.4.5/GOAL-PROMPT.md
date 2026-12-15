# Sqwidix 0.1.4.5 — промпт цели (`/goal`)

Решения Q1–Q3 приняты 2026-12-15 («по рекомендациям»), `status` в [decisions.json](./decisions.json) — `decided`. Промпт готов к запуску.

```text
/goal Выполни версию Sqwidix `0.1.4.5` (внутр. `0.1.16`) в `/home/deck/Desktop/sqwidix` на ветке `v0.1.4.0-work` строго по `docs/PLAN-QUEUE.md`, `docs/sqwidix-v0.1.4.5/REVIEW.md`, `docs/sqwidix-v0.1.4.5/USAGE-LOG.md`, `docs/sqwidix-v0.1.4.5/PLAN.md`, `docs/sqwidix-v0.1.4.5/decisions.json` и `docs/sqwidix-v0.1.4.5/PHASES.md` (все 17 пунктов `W045-01`..`W045-17`; решения владельца: Q1 — после гейта fast-forward `main` и публикация `0.1.16`, Q2 — `harness-app` остаётся AGPL-3.0-or-later и это документируется, Q3 — Send открывает Start cycle с заполненной целью; `S136-08` и декомпозицию `loop.py` не включать).

Организация и неизменные правила:
- Веди зоны параллельно субагентами (до 3 одновременно, отдельные worktree `impl/0.1.4.5-<зона>`) по волнам W1 (`Z1-CLI-CONFIG`, `Z2-SESSION-LOOP`, `Z3-CHAT`; слияние Z2 → Z1 → Z3) → W2 (`Z4-ELECTRON-UI`, `Z5-GUARDS-DOCS`) → `D1-GATE`, вливая последовательно с целевыми тестами и 4 guards.
- Сохраняй `dependencies = []` в `harness/pyproject.toml`, A20 (только `seconds` и `steps`/`cycles`, без `max_tokens`), 9 core-команд в `cli_parser.py` (новые флаги можно, удалять нельзя), абстрактные сигнатуры `ToolPort`, относительные импорты в `harness/src/harness/*.py`, Electron-only матрицу 8/8 и главный чанк `index-*.js < 320 kB`. Пол безопасности не ослаблять: `W045-05` меняет только то, как отказ сообщается модели.
- Каждый пункт закрыт только с живым вызовом и тестом; `W045-17` (CLI-smoke на mock-провайдере) и screenshot-тесты `W045-11` обязательны в гейте.
- Полный DoD: локальный гейт (`check-docs`, `gen_secret_paths`, `secret_scan`, `rename_guard`, `unwired_guard`, `run_cli_smoke.sh`, targeted `pytest`, `harness-app` `typecheck`/`vitest`/`pnpm build`/Playwright), зелёные `acceptance.yml` (5/5) и `nightly.yml` на финальном гейт-SHA; повтор ручного сценария из USAGE-LOG с таблицей «R-xx: было → стало» в `ACCEPTANCE-EVIDENCE.md`; `USER-GUIDE.md` + `WORK.md`; аннотированный тег `v0.1.4.5` на docs-коммите; `release-desktop.yml` и независимая проверка Electron-only Draft Release (8 вложений: `sha256sum --check --strict` 4/4, `cosign verify-blob`, `.deb` metadata `0.1.16`, `cmp -s`); строка 13 в `docs/PLAN-QUEUE.md` → `done`.
- По решению Q1: только после зелёного гейта и успешной независимой проверки Draft Release — fast-forward `main` до гейт-ветки (без force, при расхождении — остановись и спроси) и публикация Draft `v0.1.4.5`. При любом сбое проверки — не публиковать, остановиться с итоговой сводкой.
```
