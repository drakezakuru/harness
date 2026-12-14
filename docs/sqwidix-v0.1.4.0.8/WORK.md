# Журнал работ #8 (0.1.4.0.8) — Повторный перепоиск 50 харнессов

**Дата:** 2026-12-14  
**Ветка:** `v0.1.4.0-work`  
**База сравнения Sqwidix:** `v0.1.4.0.7` (`0.1.11`, Electron-only, SHA `f8b0c68`)  
**Финальные коммиты исследования:** `1dd3be8` (50/50 слотов + реестр) → пересобранные решения и планы в `0.1.4.1`–`0.1.4.3`

## Что выполнено

1. Проведён аудит **50/50** реальных харнессов в **10 параллельных слотах** (`S01`–`S10`, по 5 харнессов на субагента, до 3 субагентов одновременно):
   - `flagship`: **29**, `niche`: **21** (`UX-only` по лицензиям: **6** — `Claude Code`, `Crush`, `flecten`, `GitHub Copilot CLI`, `Empryo`, `FuXi`).
2. Машинная консолидация ([merge_registry.py](./merge_registry.py)) сгенерировала [MARKET-MATRIX.md](./MARKET-MATRIX.md), [proposals-registry.json](./proposals-registry.json) и [PROPOSALS-REGISTRY.md](./PROPOSALS-REGISTRY.md) (**149** предложений: `109 take`, `21 ours-better`, `19 skip`; все по A20 без лимитов токенов).
3. Опрос владельца через виджет (28 раундов × 4, все 109 `take`) и последующее инженерное ревью [REVIEW-97.md](../sqwidix-v0.1.4.1/REVIEW-97.md) распределили все **109** `take`-пунктов в чистые, сфокусированные версии без дублей и bloat:
   - **50** `accepted` (включая слитые пары) → [docs/sqwidix-v0.1.4.1/](../sqwidix-v0.1.4.1/PLAN.md) (ядро: безопасность, права, JEV, плагины, хуки, cron, loop, recovery);
   - **24** `deferred` → [docs/sqwidix-v0.1.4.2/](../sqwidix-v0.1.4.2/PLAN.md) (UX чата, Electron, единый `/rewind`, инструменты, failover провайдеров);
   - **19** `deferred` → [docs/sqwidix-v0.1.4.3/](../sqwidix-v0.1.4.3/PLAN.md) (глубокий Linux sandbox `bwrap`/`seccomp`/`Landlock`/systemd, `AcceptanceBoard`, многовкладочный UI, shadow git, MCP Ledger, opt-in память);
   - **2** `keep` (уже реализовано в коде: `H08-S03-03`, `H08-S05-03`) и **14** `rejected` (противоречия, дубли, `tree-sitter` C-зависимости, ломка `S138-06`/`B8`, платный cache-warming и bloat).
4. Все 3 будущие версии оформлены в полные папки планов с [GOAL-PROMPT.md](../sqwidix-v0.1.4.1/GOAL-PROMPT.md) для запуска в чистой сессии.
