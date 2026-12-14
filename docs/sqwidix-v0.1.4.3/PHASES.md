# 0.1.4.3 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` (после закрытия `0.1.4.2`)  
**Внутренняя версия:** `0.1.14` (тег `v0.1.4.3`, Electron-only Draft Release)  
**Машинный источник:** `docs/sqwidix-v0.1.4.3/decisions.json` (**19** пунктов; `S136-08` не включён без отдельного запроса владельца)

## Ограничения

- **Неизменные правила**: `harness/pyproject.toml` сохраняет `dependencies = []`; A20 (только `seconds` и `steps`/`cycles`, без токен-лимитов); чистая комната для `UX-only` (`H08-S04-08`, `H08-S04-10`, `H08-S08-05`, `H08-S08-06`); `S136-08` не включать.

## Декомпозиция на непересекающиеся зоны (6 зон + гейт D1)

| Волна | Зона / ветка | Пункты (19) | Владение файлами |
|---|---|---|---|
| W1 | `Z1-LINUX-SANDBOX` (`impl/0.1.4.3-Z1-LINUX-SANDBOX`) | `H08-S04-06`, `H08-S08-10`, `H08-S09-02`, `H08-S09-03`, `H08-S10-13` (5) | `seccomp_bpf.py`, `linux_sandbox.py`, `execution.py`, `verification.py` |
| W1 | `Z2-ACCEPTANCE-BOARD` (`impl/0.1.4.3-Z2-ACCEPTANCE-BOARD`) | `H08-S07-07`, `H08-S07-08`, `H08-S08-03`, `H08-S10-14` (4) | `acceptance.py`, `plugin_package.py`, `plugin_capabilities.py`, `zone_run.py` |
| W1 | `Z3-SHADOW-LEDGER-CRON` (`impl/0.1.4.3-Z3-SHADOW-LEDGER-CRON`) | `H08-S03-06`, `H08-S05-07`, `H08-S07-05`, `H08-S07-09` (4) | `shadow_git.py`, `snapshot.py`, `mcp_ledger.py`, `cron_store.py`, `cron_runner.py`, `ttsr.py`, `hooks.py` |
| W2 | `Z4-MEMORY` (`impl/0.1.4.3-Z4-MEMORY`) | `H08-S01-10`, `H08-S10-04` (2) | `memory.py`, `project_memory.py`, `memory_runtime.py`, `memory_inbox.py`, `memory_mirror.py` |
| W2 | `Z5-PREFLIGHT-MASK` (`impl/0.1.4.3-Z5-PREFLIGHT-MASK`) | `H08-S04-08`, `H08-S04-10` (2) | `preflight.py`, `layout_recovery.py`, `secret_tags.py`, `edit_hints.py` |
| W2 | `Z6-MULTITAB-UI` (`impl/0.1.4.3-Z6-MULTITAB-UI`) | `H08-S08-05`, `H08-S08-06` (2) | `file_claims.py`, `git_guard.py`, `harness-app/src/renderer/**`, `harness-app/tests/**` |
| W3 | `D1-GATE` | Интеграция, бамп `0.1.13` → `0.1.14`, `CHANGELOG.md`, локальный + CI гейт, docs, тег `v0.1.4.3`, Draft Release + независимая проверка | `pyproject.toml`, `package.json`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.3/*` |
