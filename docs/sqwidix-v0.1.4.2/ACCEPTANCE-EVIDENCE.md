# Sqwidix v0.1.4.2 — матрица приёмки

**Статус:** все **24** пункта из [decisions.json](./decisions.json) (6 зон, волны W1–W2, 2 слияния) реализованы и слиты в `v0.1.4.0-work`; гейт D1 зелёный на финальном SHA `4620856` (внутренняя версия `0.1.13`).

## Зоны и пункты (24/24)

| Волна | Зона | Пункты | Что принято | Доказательство |
|---|---|---|---|---|
| W1 | `Z1-CHAT-UX` | `H08-S01-11`, `H08-S04-16`, `H08-S04-17`, `H08-S05-09`, `H08-S06-02`, `H08-S07-02` (6) | Слияние `/btw` (`_DenyAllToolset`, max 2 steps A20, сохранение KV-кэша без засорения истории), сворачивание вставок `[Pasted text #n]` + `Ctrl-S`/`Enter`, фильтр пустых сессий + подсказка прерывания + изоляция MCP-секретов пользователя, `/keys` детектор конфликтов, санитизация ANSI/OSC (`tui/ansi_sanitize.py`) | `c889766`; `test_v0142_z1_chat_ux.py` |
| W1 | `Z2-ELECTRON-UI` | `H08-S02-05`, `H08-S02-08`, `H08-S04-09`, `H08-S07-06` (4) | Стек Escape-слоёв `openLayers`, неблокирующие suggestion-чипсы (`blocking=false`), карточки `sandbox="allow-scripts"` (без `allow-same-origin`) с проверкой человеческого жеста + `Sprint`-режим A20 (`sprint_mode.py`), кнопка «Цитировать в ввод» (без Design Mode), `/btw` popover в Electron UI | `99f03be`; `v0142-z2-ui.test.tsx` + `test_v0142_z2_cards_sprint.py` |
| W1 | `Z5-PROVIDERS` | `H08-S05-04`, `H08-S08-12`, `H08-S09-05` (3) | `env:VAR_NAME` и `!command` резолвер секретов в памяти, опциональная rate-limited проверка ключа при сохранении + хостовые gateway `headers` вне child env, буферизация `start` при failover + типизированные кулдауны (`auth` 6ч / `daily_cap` до `00:00 UTC` / `rate_limit` 60с) + zero-cost reachability в `doctor` | `5589e2f`; `test_v0142_z5_providers.py` |
| W2 | `Z3-MODES-STALLED-DOCS` | `H08-S02-07`, `H08-S08-02`, `H08-S08-04` (3) | Структурированный `plan → build` handover (`Discoveries`/`Relevant Files`/`Implementation Notes` без дубля `plan-N.md`), двухуровневый классификатор простоя `120s/600s` `stalled` в `sqwidix chat` и `sqwidix web`, ленивая загрузка `docs/harness/index.md` с `mtime`/`stat`-кэшем | `8d18f90`; `test_v0142_z3_modes_stalled_docs.py` |
| W2 | `Z4-REWIND-WORKTREES` | `H08-S01-07`, `H08-S03-10`, `H08-S01-08`, `H08-S10-10` (4) | Слияние `/rewind` (3 режима отката, закладки `/resume save <tag>`, просмотр ходов, edit-and-resend и fork), автоуборка немодифицированных worktree `maybeCleanup`, CoW-снапшоты через временный приватный `GIT_INDEX_FILE` и `<dead-end-note>` | `b4f4936`; `test_v0142_z4_rewind_worktrees.py` |
| W2 | `Z6-TOOLS-GATE` | `H08-S05-05`, `H08-S05-06`, `H08-S09-06`, `H08-S10-02` (4) | `hashline`-режим в `edit`, 1-строчный `shell-mismatch-hint` + перехват антипаттернов (`cat`/`grep`/`find`), диагностика битого JSON аргументов (`json_repair.py`) + `archive_read` (без неявного non-stream retry по B29), одноразовый `completion-gate` перед `finish` | `4ebfbcb`; `test_v0142_z6_tools_gate.py` |
| W3 | `D1-GATE` | Интеграция и релизный конвейер | Версия `0.1.13`, `CHANGELOG.md`, чистка `rename_guard` (`SQWIDIX_GATEWAY_HEADER_*`), чистка литерала в `session.py`, локальный + CI гейт | `4620856`; CI `49350928810` + `49350936456` |

## Гейт на финальном SHA `4620856`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49350928810`) — `core-and-wheels` | **success**: `4281 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49350928810`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip) |
| `acceptance.yml` (`49350928810`) — `desktop-renderer` | **success**: `typecheck` + `build` (`build-verify: ok`, chunks < 500 kB) + **84 files / 457 vitest passed** + **70 Playwright E2E passed** |
| `acceptance.yml` (`49350928810`) — `desktop-native` | **success**: Electron-only (Chromium sandbox **3 passed** + хеши renderer) |
| `acceptance.yml` (`49350928810`) — `docs-and-guards` | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `183/0` (`4934 scanned`), `rename_guard` `450 files, no unreviewed identifiers` |
| Матрица (`run-bench-matrix.sh --print-plan`) | **8/8**: `core`, `wheel`, `server`, `backend`, `pg_roundtrip`, `frontend`, `desktop_engine`, `electron` |
| `nightly.yml` (`49350936456`, `scenario=http-502`) | **success** (`http-502` green за 21с) |
| Зависимости ядра (`harness/pyproject.toml`) | `dependencies = []` (чистый Python stdlib) |

## Проверка Draft Release (Electron-only)

Workflow `release-desktop.yml` по тегу `v0.1.4.2` собирает x64/arm64 Electron `.deb` (`0.1.13`) и SPDX (`4` файла), подписывает `SHA256SUMS` (**4 строки**) через `cosign` и создаёт черновик ровно с **8 вложениями**. Независимая проверка фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
