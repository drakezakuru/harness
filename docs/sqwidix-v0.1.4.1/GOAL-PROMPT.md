# Sqwidix 0.1.4.1–0.1.4.3 — промпт цели для чистой сессии (`/goal`)

Скопируй весь блок ниже и отправь с командой `/goal` в чистой сессии. План уже пересобран, очищен от дублей/bloat и разложен по папкам `docs/sqwidix-v0.1.4.{1,2,3}/`.

---

```text
/goal Продолжи очередь версий Sqwidix с `0.1.4.1` по `0.1.4.3` включительно в worktree `/home/deck/.cache/sqwidix-v0140/work` на ветке `v0.1.4.0-work` строго по `docs/PLAN-QUEUE.md`. Не трогай `/home/deck/Desktop/sqwidix` (там старая ветка `v0.1.3-work`).

Перед стартом прочитай `AGENTS.md`, `dontdo/ЗАПРЕТЫ.md`, `docs/PLAN-QUEUE.md`, `docs/sqwidix-v0.1.4.1/{PLAN.md,decisions.json,REVIEW-97.md}`, а также `docs/sqwidix-v0.1.4.{2,3}/{PLAN.md,decisions.json}`. Списки пунктов из `decisions.json` не переписывай — исполняй строго по ним (с учётом слияний и scope_note в `PLAN.md`).

Порядок версий (строго последовательно — следующая стартует только после закрытия предыдущей в `done`):
1. `0.1.4.1` (ядро: безопасность/права/JEV, плагины и хуки, cron, цикл/кэш/протокол/crash-recovery — 50 пунктов, чистый Python stdlib).
2. `0.1.4.2` (UX чата и Electron, единый `/rewind`, инструменты и провайдеры — 24 пункта).
3. `0.1.4.3` (глубокий Linux sandbox `bwrap`/`seccomp`/`Landlock`/systemd, `AcceptanceBoard`, shadow git, MCP Ledger, многовкладочный UI и opt-in память — 19 пунктов; `S136-08` не включать без отдельного запроса владельца).

Организация работы и неизменные правила серии:
- Для каждой версии сначала создай `docs/sqwidix-v<версия>/PHASES.md` с декомпозицией на непересекающиеся по файлам зоны и волны (в `0.1.4.1` строго соблюдай разделы «Слияния» и «примечание» из `PLAN.md`).
- Реализацию зон веди параллельно субагентами (до 3 одновременно) в отдельных worktree/ветках `impl/<версия>-<зона>` от вершины `v0.1.4.0-work`; вливай последовательно с целевыми тестами и guards после каждого merge.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []` (без тяжёлых нативных C-зависимостей).
- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только MIT/Apache-2.0/BSD; все `UX-only` пункты (AGPL/FSL/BUSL/Proprietary — Claude Code, Crush, flecten, Copilot CLI, Empryo, FuXi) реализуются строго чистой комнатой без копирования кода.
- Ключи только `0600` вне git; секреты не логировать и не печатать. Полные сьюты — в GitHub Actions / `amazon-kokoleka`; все цифры строго из машинных источников.
- Десктопный стек после `0.1.4.0.7`: Electron-only (`harness-app/`); системный Rust вне GUI (`rust_supervisor.rs`, `h_rust_supervisor.rs`) сохраняется; матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`).
- На каждую версию полный DoD: локальный гейт (`check-docs`, `gen_secret_paths`, `secret_scan`, `rename_guard`, targeted `pytest`, `harness-app` `typecheck`/`vitest`/`pnpm build`), зелёные `acceptance.yml` (5/5 jobs) и `nightly.yml` (`-f scenario=http-502`, если `SQWIDIX_MINIMAX_LIVE_KEY` ещё не обновлён) на финальном гейт-SHA, `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, аннотированный тег `v0.1.4.N` на docs-коммите (diff с гейт-SHA — только docs), сборка `release-desktop.yml` и независимая проверка Electron-only Draft Release (8 вложений: 2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` из 4 строк, `SHA256SUMS.sigstore.json`, 2 docs; `sha256sum --check --strict`, `cosign verify-blob`, `.deb` metadata, `cmp -s`), обновление `docs/PLAN-QUEUE.md` (`done`).

Стоп-точки (не импровизируй, остановись и запроси владельца):
- Публикация любого Draft Release — НЕ выполнять.
- Новая платная квота/маршрут или расхождение с `decisions.json`.
- После закрытия `0.1.4.3` в `done` остановись с итоговой сводкой `0.1.4.1`–`0.1.4.3` и запроси решение по публикации Draft Releases и дальнейшим планам.
```
