# 0.1.4.2 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` (после закрытия `0.1.4.1`)  
**Внутренняя версия:** `0.1.13` (тег `v0.1.4.2`, Electron-only Draft Release)  
**Машинный источник:** `docs/sqwidix-v0.1.4.2/decisions.json` (**24** пункта, **2** слияния)

## Слияния и ограничения

- **`/btw`** (`H08-S01-11 + H08-S04-16`): единый ephemeral `/btw` в `sqwidix chat` и Electron UI (`_DenyAllToolset`, max 2 steps A20, переиспользование system prompt, нормализованной истории и схем инструментов без засорения сессии).
- **`/rewind`** (`H08-S01-07 + H08-S03-10`): единый `/rewind` (`Esc Esc`) с 3 режимами отката (`conversation+files`, `conversation`, `files`), закладками `/resume save <tag>`, edit-and-resend и fork.
- **Scope-уточнения**:
  - `H08-S07-06`: **только** кнопка «Цитировать в ввод» в Electron UI, **без** Design Mode DOM-инспектора.
  - `H08-S09-06`: диагностика битого JSON аргументов и `archive_read`, **без** неявного non-stream retry (B29).
- **Неизменные правила**: `harness/pyproject.toml` сохраняет `dependencies = []`; A20 (только `seconds` и `steps`/`cycles`); чистая комната для `UX-only` (`H08-S01-11`, `H08-S04-09`, `H08-S05-09`, `H08-S09-06`).

## Декомпозиция на непересекающиеся зоны (6 зон + гейт D1)

| Волна | Зона / ветка | Пункты (24) | Владение файлами |
|---|---|---|---|
| W1 | `Z1-CHAT-UX` (`impl/0.1.4.2-Z1-CHAT-UX`) | `H08-S01-11`, `H08-S04-16`, `H08-S04-17`, `H08-S05-09`, `H08-S06-02`, `H08-S07-02` (6) | `tui/chat_repl.py`, `btw.py` (новый), `keymap_conflicts.py` (новый), `tui/ansi_sanitize.py` (новый), `session.py` (фильтр пустых сессий) |
| W1 | `Z2-ELECTRON-UI` (`impl/0.1.4.2-Z2-ELECTRON-UI`) | `H08-S02-05`, `H08-S02-08`, `H08-S04-09`, `H08-S07-06` (4) | `harness-app/src/renderer/**`, `harness-app/tests/**`, `summary_cards.py`, `sprint_mode.py` (новый) |
| W1 | `Z5-PROVIDERS` (`impl/0.1.4.2-Z5-PROVIDERS`) | `H08-S05-04`, `H08-S08-12`, `H08-S09-05` (3) | `llm_profiles.py`, `live_provider.py`, `model_orchestrator.py`, `model.py`, `config.py`, `diagnostics.py` |
| W2 | `Z3-MODES-STALLED-DOCS` (`impl/0.1.4.2-Z3-MODES-STALLED-DOCS`) | `H08-S02-07`, `H08-S08-02`, `H08-S08-04` (3) | `modes.py`, `progress_heartbeat.py`, `harness-remote/src/harness_remote/web_stream.py`, `instructions.py`, `context_refs.py` |
| W2 | `Z4-REWIND-WORKTREES` (`impl/0.1.4.2-Z4-REWIND-WORKTREES`) | `H08-S01-07`, `H08-S03-10`, `H08-S01-08`, `H08-S10-10` (4) | `rewind.py`, `snapshot.py`, `zone_worktree.py`, `session.py` |
| W2 | `Z6-TOOLS-GATE` (`impl/0.1.4.2-Z6-TOOLS-GATE`) | `H08-S05-05`, `H08-S05-06`, `H08-S09-06`, `H08-S10-02` (4) | `edit_blocks.py`, `tools.py`, `shell_hints.py` (новый), `compaction.py`, `json_repair.py` (новый), `acceptance.py`, `loop.py` |
| W3 | `D1-GATE` | Интеграция, бамп `0.1.12` → `0.1.13`, `CHANGELOG.md`, локальный + CI гейт, docs, тег `v0.1.4.2`, Draft Release + независимая проверка | `pyproject.toml`, `package.json`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.2/*` |
