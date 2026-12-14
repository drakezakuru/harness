# Журнал работ #8 (0.1.4.0.8) — Повторный перепоиск 50 харнессов

**Дата:** 2026-12-14  
**Ветка:** `v0.1.4.0-work`  
**База сравнения Sqwidix:** `v0.1.4.0.7` (`0.1.11`, Electron-only, SHA `f8b0c68`)  
**Финальные коммиты исследования:** `1dd3be8` (50/50 слотов + реестр) → решение владельца в [decisions.json](./decisions.json)

## Что выполнено

1. Проведён аудит **50/50** реальных харнессов в **10 параллельных слотах** (`S01`–`S10`, по 5 харнессов на субагента, до 3 субагентов одновременно):
   - `flagship`: **29** (вкл. актуальные версии Claude Code, Codex CLI, Gemini CLI, OpenCode, Qwen Code, OpenHands, goose, Aider, Cline, Kilo Code, SWE-agent, mini-swe-agent, DeepSeek Harness, Hermes Agent, Roo Code, Crush, Plandex, flecten, Mistral Vibe, Kimi CLI, Pi, Oh My Pi, Continue, Copilot CLI, Freebuff, jcode, Codewhale, DeepSeek Reasonix, OpenInterpreter).
   - `niche`: **21** (Octomind, FreeHand, herdr, Paradev, SoduWork, loopx, HelixHarness, the-pair, Empryo, Orkas, HarnessRouter, RuoCun, FuXi, Janus, Stakpak Agent, ai-bwrap, QodeX, heddle, praex-cli, openrig, ouroboros).
   - Строго `UX-only` (AGPL/FSL/BUSL/Proprietary — без копирования кода): **6** (`Claude Code`, `Crush`, `flecten`, `GitHub Copilot CLI`, `Empryo`, `FuXi`).
2. Машинная консолидация ([merge_registry.py](./merge_registry.py)) сгенерировала:
   - [MARKET-MATRIX.md](./MARKET-MATRIX.md) — сводная матрица возможностей всех 50 харнессов + «аудит лишнего»;
   - [proposals-registry.json](./proposals-registry.json) и [PROPOSALS-REGISTRY.md](./PROPOSALS-REGISTRY.md) — **149** предложений (`109 take`, `21 ours-better`, `19 skip`; все без лимитов токенов по A20).
3. Опрос владельца через виджет (28 раундов × 4, все 109 `take`) распределил пункты:
   - **97** `take` → [docs/sqwidix-v0.1.4.1/](../sqwidix-v0.1.4.1/PLAN.md) (`H08-S01-11` + `H08-S04-16` объединены в один `/btw`);
   - **12** `deferred` → [docs/sqwidix-v0.1.4.2/](../sqwidix-v0.1.4.2/PLAN.md);
   - **0** `rejected`.
4. Для защиты `0.1.4.1` от раздувания, дублей и уже существующего кода подготовлено инженерное ревью [REVIEW-97.md](../sqwidix-v0.1.4.1/REVIEW-97.md) и стартовый промпт [GOAL-PROMPT.md](../sqwidix-v0.1.4.1/GOAL-PROMPT.md).
