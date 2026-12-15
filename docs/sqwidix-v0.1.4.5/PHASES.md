# 0.1.4.5 — фазы, зоны и волны реализации

**База:** `v0.1.4.0-work` @ `073b39e` (после закрытия `0.1.4.4`)
**Внутренняя версия:** `0.1.16` (тег `v0.1.4.5`, Electron-only Draft Release)
**Машинный источник:** `docs/sqwidix-v0.1.4.5/decisions.json` (**17** пунктов: 6 P1 + 9 P2 + полировка + 2 защитные проверки)

## Декомпозиция на непересекающиеся зоны (5 зон в 2 волнах + гейт D1)

| Волна | Зона / ветка | Пункты | Владение файлами |
|---|---|---|---|
| W1 | `Z1-CLI-CONFIG` (`impl/0.1.4.5-Z1-CLI-CONFIG`) | `W045-01`, `W045-04`, `W045-13` (CLI-часть) | `cli.py`, `cli_parser.py`, `cli_extras.py`, `modes.py`, `project.py`, `diagnostics.py`, `tests/test_v0145_z1_cli_config.py` |
| W1 | `Z2-SESSION-LOOP` (`impl/0.1.4.5-Z2-SESSION-LOOP`) | `W045-03`, `W045-05`, `W045-06`, `W045-07`, `W045-14` | `session.py`, `jev.py`, `local_mode.py`, `loop.py`, `approvals.py`, `limits.py`, `config.py`, `skills_kb.py`, `summary_cards.py`, `repeat_guard.py`, `tests/test_v0145_z2_session_loop.py` |
| W1 | `Z3-CHAT` (`impl/0.1.4.5-Z3-CHAT`) | `W045-02`, `W045-08`, `W045-09`, `W045-10` | `tui/chat_repl.py`, `intake.py`, `project_intake.py`, `btw.py`, `tests/test_v0145_z3_chat.py` |
| W2 | `Z4-ELECTRON-UI` (`impl/0.1.4.5-Z4-ELECTRON-UI`) | `W045-11`, `W045-12`, `W045-13` (UI-часть) | `harness-app/src/renderer/cycle/**`, `harness-app/src/renderer/shell/Composer.tsx`, `harness-app/src/renderer/shell/StudioShell.tsx`, `harness-app/src/renderer/styles/**`, `harness-app/src/renderer/i18n/**` (новый), `harness-app/e2e/**`, `harness-app/tests/**` |
| W2 | `Z5-GUARDS-DOCS` (`impl/0.1.4.5-Z5-GUARDS-DOCS`) | `W045-15`, `W045-16`, `W045-17` | `README.md`, `AGENTS.md`, `backend/AGENTS.md`, `docs/README.md`, `scripts/unwired_guard.py`, `scripts/unwired-allowlist.json`, `scripts/check-docs`, `checks/run_cli_smoke.sh`, `harness/tests/test_v0145_cli_smoke.py`, `harness/tests/fixtures/mock_provider.py`, `.github/workflows/acceptance.yml` |
| W3 | `D1-GATE` | Интеграция, бамп `0.1.15` → `0.1.16`, `CHANGELOG.md`, локальный + CI-гейт, docs (`ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`), тег `v0.1.4.5`, Draft Release + независимая проверка | `pyproject.toml` ×2, `package.json`, `CHANGELOG.md`, `docs/sqwidix-v0.1.4.5/*`, `docs/PLAN-QUEUE.md` |

### Стыки зон

- `W045-04` (Z1) добавляет флаги `--approval` / `--phase` в `cli.py` и передаёт их в `run_chat(...)` уже разложенными. `chat_repl.py` (Z3) получает готовые значения; `/mode` внутри чата Z3 переводит на тот же `split_cli_mode` без изменения его сигнатуры.
- `W045-05` (Z2) вводит `limits.denied_in_row` в `config.py`/`limits.py`; Z1 только печатает его в `doctor` после слияния W1.
- `W045-17` (Z5) идёт во второй волне специально: smoke проверяет уже исправленное поведение Z1–Z3 и сразу становится регрессионной сеткой.
- `W045-16` первым коммитом фиксирует текущий allowlist (зелёный гейт), вторым — убирает из allowlist модули, подключённые в этой версии.

## Порядок слияния и проверки

1. W1 (`Z1`, `Z2`, `Z3`) — параллельно в отдельных worktree `/home/deck/.cache/sqwidix-v0140/w-0145-z{1,2,3}`. Слияние последовательно `Z2 → Z1 → Z3` (Z2 меняет `config.py`, который читает Z1), после каждого — таргетный `pytest` и 4 guards.
2. W2 (`Z4`, `Z5`) — от вершины после W1. После Z4 — `typecheck`, `vitest`, `pnpm build` (entry < 320 kB), Playwright с новыми screenshot-тестами. После Z5 — `run_cli_smoke.sh` локально (< 60 с, без сети) и `unwired_guard.py`.
3. `D1-GATE`: бамп `0.1.16`, полный локальный + CI-гейт (`acceptance.yml` 5/5 + `nightly.yml`), повтор ручного сценария из [USAGE-LOG.md](./USAGE-LOG.md) с записью результата в `ACCEPTANCE-EVIDENCE.md` (каждый R-xx: было → стало), docs-коммит, аннотированный тег `v0.1.4.5`, независимая проверка 8 вложений Draft Release, строка 13 в `docs/PLAN-QUEUE.md` → `done`. Затем по решению Q1 — fast-forward `main` (без force) и публикация `0.1.16`.
