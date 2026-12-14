# 0.1.4.1 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` (`718833c`)  
**Внутренняя версия:** `0.1.12` (тег `v0.1.4.1`, Electron-only Draft Release)  
**Машинный источник:** `docs/sqwidix-v0.1.4.1/decisions.json` (**50** пунктов, **3** слияния)

## Слияния и ограничения

- **plugin-integrity** (`H08-S02-02 + H08-S10-12 + H08-S10-15`): единый canonical `package-digest`, хранение грантов вне хешируемой папки, audit `argv + sha256(stdout/stderr)`, worktree symlink check (`Origin`/`Host` уже в `web_auth.py`).
- **repeat-guard** (`H08-S06-12 + H08-S10-08`): единый `RepeatGuard` в `loop.py` (`shown`/`returned`, периоды `1..10`, churn-окно, сброс только при реальной мутации дерева `note_tree_moved`, лимит шагов A20).
- **prefix-cache-compaction** (`H08-S03-01 + H08-S03-02 + H08-S06-06`): `ClosedWindow` запускается строго внутри `polling`-окна компакции при стабильном `PromptPrefixPin`.
- **Scope-уточнения**:
  - `H08-S04-12`: `::ffff:` уже есть в `network_gate.py`; добираем hex/octal/decimal IPv4, IP pinning, per-origin approvals, high-entropy/oversized query.
  - `H08-S10-01`: привязка гранта к точной нормализованной команде + `neverBlanket`, **без** авто-`git stash`.
- **Неизменные правила**: `harness/pyproject.toml` сохраняет `dependencies = []`; A20 (только время и шаги, без токен-лимитов); чистая комната для `UX-only` (`H08-S04-03`, `H08-S09-08`).

## Декомпозиция на непересекающиеся зоны (10 зон + гейт D1)

| Волна | Зона / ветка | Пункты (50) | Владение файлами |
|---|---|---|---|
| W1 | `Z1A-PERM-JEV` (`impl/0.1.4.1-Z1A-PERM-JEV`) | `H08-S01-06`, `H08-S01-09`, `H08-S02-01`, `H08-S03-08`, `H08-S03-09` (5) | `permissions.py`, `jev.py`, `approvals.py`, `saved_approvals.py`, `policy_rails.py` (новый) |
| W1 | `Z2A-PLUGINS` (`impl/0.1.4.1-Z2A-PLUGINS`) | `H08-S01-05`, `H08-S02-02`, `H08-S03-07`, `H08-S07-04`, `H08-S10-03`, `H08-S10-12`, `H08-S10-15` (7) | `plugins.py`, `plugin_package.py`, `plugins_store.py`, `plugin_capabilities.py`, `cli_plugins.py`, `zone_worktree.py` |
| W1 | `Z3-CRON-LOCKS` (`impl/0.1.4.1-Z3-CRON-LOCKS`) | `H08-S02-04`, `H08-S08-09`, `H08-S09-07`, `H08-S10-06`, `H08-S10-09` (5) | `cron_store.py`, `cron_schedule.py`, `cron_runner.py`, `harness-remote/src/harness_remote/handoff.py` |
| W2 | `Z1B-SAFETY-GUARD` (`impl/0.1.4.1-Z1B-SAFETY-GUARD`) | `H08-S04-14`, `H08-S06-01`, `H08-S06-08`, `H08-S08-08`, `H08-S10-01`, `H08-S10-05` (6) | `safety.py`, `_shell_secret_dumps.py` (новый), `memory.py`, `mcp.py`, `saved_approvals.py` |
| W2 | `Z2B-HOOKS` (`impl/0.1.4.1-Z2B-HOOKS`) | `H08-S01-01`, `H08-S02-06`, `H08-S04-03`, `H08-S06-11` (4) | `hooks.py`, `cli_parser.py`, `cli_extras.py` |
| W2 | `Z4A-LOOP-CACHE` (`impl/0.1.4.1-Z4A-LOOP-CACHE`) | `H08-S03-01`, `H08-S03-02`, `H08-S06-06`, `H08-S06-10`, `H08-S06-12`, `H08-S10-08` (6) | `compaction.py`, `prompt_prefix_pin.py` (новый), `repeat_guard.py` (новый), `loop.py`, `goal.py` |
| W3 | `Z1C-SANDBOX-NET` (`impl/0.1.4.1-Z1C-SANDBOX-NET`) | `H08-S01-03`, `H08-S02-09`, `H08-S03-05`, `H08-S04-12` (4) | `execution_base.py`, `execution.py`, `network_gate.py`, `diagnostics.py`, `config.py` |
| W3 | `Z1D-TRUST-MCP` (`impl/0.1.4.1-Z1D-TRUST-MCP`) | `H08-S01-04`, `H08-S02-03`, `H08-S05-01`, `H08-S05-02`, `H08-S09-08` (5) | `trust.py`, `terminal_sanitize.py` (новый), `children.py`, `mcp_stdio.py`, `secret_manager.py` (новый) |
| W3 | `Z4B-PROTO-RECOVERY` (`impl/0.1.4.1-Z4B-PROTO-RECOVERY`) | `H08-S05-08`, `H08-S05-10`, `H08-S06-05`, `H08-S07-03`, `H08-S08-11`, `H08-S09-01` (6) | `snapshot.py`, `write_journal.py`, `rewind.py`, `session.py`, `summary_cards.py`, `cli.py` |
| W4 | `Z4C-TOOLS-SUBAGENTS` (`impl/0.1.4.1-Z4C-TOOLS-SUBAGENTS`) | `H08-S06-04`, `H08-S10-11` (2) | `background.py`, `tools.py`, `subagent_registry.py`, `persistent_worker.py`, `acp.py` |
| W4 | `D1-GATE` | Интеграция CLI/контрактов, бамп версии `0.1.11` → `0.1.12`, правило тегов `v0.1.4.*` в `release-desktop.yml`, локальный + CI гейт, docs, тег `v0.1.4.1`, проверка Draft Release | `pyproject.toml`, `package.json`, `release-desktop.yml`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.1/*` |

## Порядок слияния и проверки

1. Внутри каждой волны субагенты работают параллельно (до 3 одновременно) в отдельных worktree `/home/deck/.cache/sqwidix-v0140/w-0141-<zone>`.
2. После завершения зоны — последовательный `git merge --no-ff` в `v0.1.4.0-work`, таргетный `pytest` затронутых тестов и проверка guards.
3. Следующая волна ответвляется строго от обновлённой вершины `v0.1.4.0-work`.
4. На финальном гейт-SHA: локальные guards + `harness-app` (`typecheck`, `vitest`, `build`) + `acceptance.yml` (5/5) + `nightly.yml` (`scenario=http-502`), затем docs-коммит (`ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`), аннотированный тег `v0.1.4.1`, `release-desktop.yml` и независимая проверка 8 вложений Draft Release.
