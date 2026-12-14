# Sqwidix 0.1.4.1 (+ 0.1.4.2) — промпт цели для чистой сессии (`/goal`)

Скопируй весь блок ниже и отправь с командой `/goal` в чистой сессии.

---

```text
/goal Продолжи работу над Sqwidix в worktree `/home/deck/.cache/sqwidix-v0140/work` на ветке `v0.1.4.0-work` строго по `docs/PLAN-QUEUE.md`. Не трогай `/home/deck/Desktop/sqwidix` (там старая ветка `v0.1.3-work`).

Перед стартом прочитай `AGENTS.md`, `dontdo/ЗАПРЕТЫ.md`, `docs/PLAN-QUEUE.md`, `docs/sqwidix-v0.1.4.1/PLAN.md`, `docs/sqwidix-v0.1.4.1/decisions.json`, `docs/sqwidix-v0.1.4.1/REVIEW-97.md`, а также `docs/sqwidix-v0.1.4.2/PLAN.md` и `docs/sqwidix-v0.1.4.2/decisions.json`.

ВАЖНЫЙ ПЕРВЫЙ ШАГ (стоп-точка перед написанием кода):
В `docs/sqwidix-v0.1.4.1/PLAN.md` сейчас 97 пунктов из повторного аудита 50 харнессов (`docs/sqwidix-v0.1.4.0.8/`), но в `docs/sqwidix-v0.1.4.1/REVIEW-97.md` найдены уже реализованные в коде элементы (`H08-S05-03`, `H08-S03-03`, часть `H08-S10-12`/`H08-S04-12`), противоречие `H08-S01-02` vs `H08-S09-07`, ломка zero-dep `pyproject.toml` (`tree-sitter` в `H08-S04-05`/`H08-S09-04`), конфликт с `S138-06`/`B8` (`H08-S07-01`), платный idle cache-warming (`H08-S04-02`) и крупные дубли (`loop`, `rewind`, `plugins`, `memory`).
1. Сначала коротко спроси владельца (через `ask_question`), утверждает ли он зачистку по `REVIEW-97.md` (или свой вариант списка).
2. После ответа владельца обнови `docs/sqwidix-v0.1.4.1/decisions.json`, `PLAN.md` и (если что-то перенесено) `docs/sqwidix-v0.1.4.2/{decisions.json,PLAN.md}` + `docs/sqwidix-v0.1.4.0.8/decisions.json` (через `merge_registry.py`), и только затем составь `docs/sqwidix-v0.1.4.1/PHASES.md` с непересекающимися зонами и волнами.

Правила реализации и выпуска (неизменные):
- Реализация фазами/волнами: до 3 параллельных субагентов одновременно в отдельных worktree/ветках `impl/0.1.4.1-<зона>` от вершины `v0.1.4.0-work`; слияние последовательно с целевыми тестами после каждого merge.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []` (никаких обязательных тяжёлых C-зависимостей вроде `tree-sitter`).
- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только из MIT/Apache-2.0/BSD; все пункты `UX-only` (AGPL/FSL/BUSL/Proprietary — Claude Code, Crush, flecten, Copilot CLI, Empryo, FuXi) реализуются строго чистой комнатой с нуля, без копирования кода.
- Ключи только `0600` вне git; секреты не логировать и не печатать; прогон `acceptance.yml` и `nightly.yml` (`-f scenario=http-502`, если `SQWIDIX_MINIMAX_LIVE_KEY` ещё не обновлён) в GitHub Actions.
- Внимательно соблюдай десктопный стек: только Electron (`harness-app/`, Tauri удалён в `0.1.4.0.7`); системный Rust вне GUI (`rust_supervisor.rs`, `h_rust_supervisor.rs`) сохраняется; матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`); Draft Release Electron-only (8 вложений: 2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` из 4 строк, `SHA256SUMS.sigstore.json`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`).
- Перед тегом: полный локальный гейт (`check-docs`, `gen_secret_paths`, `secret_scan`, `rename_guard`, targeted `pytest`, `harness-app` `typecheck`/`vitest`/`pnpm build`), зелёные 5/5 jobs `acceptance.yml` и `nightly.yml`, `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, аннотированный тег `v0.1.4.1` на docs-коммите, независимая проверка Electron-only Draft Release (`sha256sum`, `cosign verify-blob`, `.deb` metadata, `cmp -s`), обновление `docs/PLAN-QUEUE.md` (`0.1.4.1` -> `done`).

Стоп-точки (не импровизируй, остановись и запроси владельца):
- Утверждение отсева `REVIEW-97.md` до старта `PHASES.md` / кодинга.
- Публикация Draft Release — НЕ выполнять без команды владельца.
- После закрытия `0.1.4.1` в `done` остановись с итоговой сводкой и спроси о старте `0.1.4.2` (по `docs/sqwidix-v0.1.4.2/PLAN.md`) и публикации черновика `v0.1.4.1`.
```
