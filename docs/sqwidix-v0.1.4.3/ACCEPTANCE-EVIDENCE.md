# Sqwidix v0.1.4.3 — матрица приёмки

**Статус:** все **19** пунктов из [decisions.json](./decisions.json) (6 зон, волны W1–W2; `S136-08` не включён без отдельного запроса владельца) реализованы и слиты в `v0.1.4.0-work`; гейт D1 зелёный на финальном SHA `c449321` (внутренняя версия `0.1.14`).

## Зоны и пункты (19/19)

| Волна | Зона | Пункты | Что принято | Доказательство |
|---|---|---|---|---|
| W1 | `Z1-LINUX-SANDBOX` | `H08-S04-06`, `H08-S08-10`, `H08-S09-02`, `H08-S09-03`, `H08-S10-13` (5) | Transient systemd user scope (`KillMode=control-group`), чистый stdlib BPF `seccomp` (`no_network`, `--check`, fail-closed код `126`), `bwrap` `privateLoopback` (маскирование кредов `/dev/null`, `/etc/resolv.conf` при приватном `/run`), read-only `git-common-dir` + CoW `bwrap --overlay` с показом `D`/`R`, fail-closed `exec_sandbox` (`O_NOFOLLOW`, `(st_dev, st_ino)`, запрет `st_nlink > 1`, `SandboxUnavailable`) | `3367df2`; `test_v0143_z1_linux_sandbox.py` |
| W1 | `Z2-ACCEPTANCE-BOARD` | `H08-S07-07`, `H08-S07-08`, `H08-S08-03`, `H08-S10-14` (4) | Структурированные `evidenceRefs` с верификацией артефактов, стагнация по SHA-256 отпечатку дефектов + Ed25519-подпись плагинов и `CapabilityCeiling`, пост-ревью `review-impact`, `EvidenceSpan` (±3 строки), `StagnationDetector4`, `Watchdog` A20 от исходного `created_at` и `IdempotentRetryOnce` (ровно 1 ретрай по `idempotency_key`) | `f2797ec`; `test_v0143_z2_acceptance_board.py` |
| W1 | `Z3-SHADOW-LEDGER-CRON` | `H08-S03-06`, `H08-S05-07`, `H08-S07-05`, `H08-S07-09` (4) | Общий `ShadowGitStore` с дедупликацией `objects/` и pruning refs, `McpLedger` с маркер-блоками, приоритетом пользовательских записей и проверкой хешей на старте, `cron` (`turn_id`, `focus_wait`, L1-пресеты `report_only`/`draft_only`/`watch_only`, `public_safe_text`), облегчённый TTSR (`ttsr.py`) на regex/AST | `23277b3`; `test_v0143_z3_shadow_ledger_cron.py` |
| W2 | `Z4-MEMORY` | `H08-S01-10`, `H08-S10-04` (2) | Opt-in `/memory inbox` (off по умолчанию, только `propose` для агента, `0600`/`0700`, `dry_run`/`approve`/`reject`), двустороннее зеркало `MEMORY.md` (сохранение ручных блоков) + SQLite FTS5 поиск с fallback | `3a7c9e1`; `test_v0143_z4_memory.py` |
| W2 | `Z5-PREFLIGHT-MASK` | `H08-S04-08`, `H08-S04-10` (2) | Чистая комната: Zero-Step Preflight (<150мс, 0 LLM steps A20) + не-мутирующая подсказка раскладки `EN <-> RU`; destination-bound эфемерные HMAC-SHA256 теги секретов (`secret_tags.py`, fail-closed approval hook) + `edit_hints.py` под семейство моделей | `69a1ab5`; `test_v0143_z5_preflight_mask.py` |
| W2 | `Z6-MULTITAB-UI` | `H08-S08-05`, `H08-S08-06` (2) | Чистая комната: `advisory file claims` (`file_claims.py`, `0600`, `FileClaimBadge`) + жёсткая блокировка мутирующего Git при чужом активном шаге (`git_guard.py`); lazy-loaded вертикальный `CheckpointRail` с цветными точками статусов и read-only предпросмотром с затемнением | `55d0c21`; `test_v0143_z6_claims.py` + `v0143-z6-multitab.test.tsx` |
| W3 | `D1-GATE` | Интеграция и релизный конвейер | Версия `0.1.14`, `CHANGELOG.md`, исправление DOM-порядка фокуса `Jump to latest` vs `CheckpointRail` в `ConversationPane.tsx`, локальный + CI гейт | `c449321`; CI `49363409193` + `49363416572` |

## Гейт на финальном SHA `c449321`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49363409193`) — `core-and-wheels` | **success**: `4379 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49363409193`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip) |
| `acceptance.yml` (`49363409193`) — `desktop-renderer` | **success**: `typecheck` + `build` (`build-verify: ok`, chunks < 500 kB) + **85 files / 464 vitest passed** + **70 Playwright E2E passed** |
| `acceptance.yml` (`49363409193`) — `desktop-native` | **success**: Electron-only (Chromium sandbox **3 passed** + хеши renderer) |
| `acceptance.yml` (`49363409193`) — `docs-and-guards` | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `183/0` (`4962 scanned`), `rename_guard` `448 files, no unreviewed identifiers` |
| Матрица (`run-bench-matrix.sh --print-plan`) | **8/8**: `core`, `wheel`, `server`, `backend`, `pg_roundtrip`, `frontend`, `desktop_engine`, `electron` |
| `nightly.yml` (`49363416572`, `scenario=http-502`) | **success** (`http-502` green за 26с) |
| Зависимости ядра (`harness/pyproject.toml`) | `dependencies = []` (чистый Python stdlib) |

## Проверка Draft Release (Electron-only)

Workflow `release-desktop.yml` по тегу `v0.1.4.3` собирает x64/arm64 Electron `.deb` (`0.1.14`) и SPDX (`4` файла), подписывает `SHA256SUMS` (**4 строки**) через `cosign` и создаёт черновик ровно с **8 вложениями**. Независимая проверка фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
