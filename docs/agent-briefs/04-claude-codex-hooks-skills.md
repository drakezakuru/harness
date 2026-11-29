# Agent Brief 04 — Claude Code / Codex / Cross-Harness Skills (`REVERSES-2026-10-19`)

## Роль субагента
`Hooks Engine & Cross-Harness Skills Marketplace Engineer`

## Источники (уже локально)
- `/home/deck/Desktop/reversea/REVERSES-2026-10-19/РЕКОМЕНДАЦИЯ-ДЛЯ-ХАРНЕССА.md`
- `/home/deck/Desktop/reversea/REVERSES-2026-10-19/CLAUDE/` (33 hook-события, 6 permission-режимов, `SKILL.md` spec, индексы 315/2283 плагинов)
- `/home/deck/Desktop/reversea/REVERSES-2026-10-19/CODEX/` (`codex-rs/skills`, `codex-rs/ext/skills`, `CODEX-HARNESS/`)
- Наш код: `harness/src/harness/skills_kb.py`, `harness/src/harness/skills_marketplace.py`, `skills/skills-index.json`

## Что именно разобрать и реализовать
1. **Hook-движок (как в Claude Code):**
   - Реализуй минимум 4 ключевых hook-события в `harness`: `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`.
   - Подключи на `UserPromptSubmit` реальный хук `Z.A.E.B.A.L` (сейчас он подключён как `SKILL.md` знание, а хук превратит его в настоящий авто-триггер при зацикливании/раздражении).
2. **Универсальный формат скиллов и совместимость маркетплейса с другими харнессами:**
   - Проведи сверку `skills/skills-index.json` + `SKILL.md` frontmatter (`name`, `description`, опционально `tags`, `allowed-tools`, `license`) со стандартами **Claude Code** (`anthropics/skills`), **Codex** (`codex-rs/skills`), **Hermes** и **Antigravity**.
   - Добавь в `harness skills install` флаг `--target <harness|claude|codex|antigravity|hermes>` (или симлинки/экспорт в `~/.claude/skills/`, `~/.codex/skills/`, `~/.gemini/antigravity/skills/`), чтобы один и тот же маркетплейс ставил скиллы в любой агент на машине.
   - Добавь генератор `skills-index.json` (CI/скрипт), который автоматически считает `sha256` для всех `SKILL.md` перед пушем на GitHub.

## Критерий готовности
- Hook-события + авто-генератор `sha256` для `skills-index.json` + мульти-таргет установка в `skills_marketplace.py` с pytest-тестами.
